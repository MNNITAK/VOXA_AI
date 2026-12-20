"use client";

import { ArrowLeft, Play, Plus, RotateCcw, XCircle } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useFormatter, useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, Button, Card, ErrorState, Modal, SectionTitle, Skeleton, useToast } from "@/components/ui";
import { emptyEntry, intents, type Entry, type EntryDetail, type EntryOut } from "@/features/b6.api";
import { EntryForm, StatusBadge, TestPhaseNotice, WhyNot } from "@/features/b6.parts";
import { useAsync } from "@/lib/hooks";

const EDITABLE = ["draft", "scheduled", "paused"];
const OVER = ["done", "failed", "cancelled", "missed"];

/** Runs one action at a time and says what went wrong. */
function useAction(onDone: () => void) {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const run = async (name: string, action: () => Promise<unknown>) => {
    setBusy(name);
    try {
      await action();
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "danger");
      return false;
    } finally {
      setBusy(null);
      onDone();
    }
  };
  return { busy, run };
}

export default function CallListPage() {
  const { id } = useParams<{ id: string }>();
  const t = useTranslations("b6");
  const toast = useToast();
  const { data, loading, error, reload } = useAsync(() => intents.get(id), [id], { pollMs: 8000 });
  const { busy, run } = useAction(reload);
  const [open, setOpen] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [adding, setAdding] = useState<Entry | null>(null);
  /** A call on a list that the one being added looks like. */
  const [similar, setSimilar] = useState<string | null>(null);

  if (loading && !data) return <Skeleton className="h-96" />;
  if (!data) {
    return (
      <Card>
        <ErrorState message={error ?? ""} onRetry={reload} />
      </Card>
    );
  }
  const { counts, entries } = data;
  const again = entries.filter((e) => e.status === "failed" && !e.repeated_by && e.why?.kind !== "refused").length;

  const start = () =>
    run("start", async () => {
      const wrong = (await intents.start(id)).filter((row) => row.status === "rejected");
      if (wrong.length) toast(t("notStarted", { count: wrong.length, error: wrong[0].error ?? "" }), "danger");
    });
  const closeAdding = () => {
    setAdding(null);
    setSimilar(null);
  };
  const add = async (entry: Entry) => {
    let asked = false;
    const done = await run("add", async () => {
      const [row] = (await intents.add(id, [entry], false, similar === null ? [] : [0])).items;
      if (row.status === "duplicate") throw new Error(t("duplicates", { count: 1 }));
      if (row.status === "rejected") throw new Error(row.error ?? "");
      if (row.status === "similar") {
        asked = true;
        setSimilar(row.like ?? "");
      }
    });
    if (done && !asked) closeAdding();
  };

  return (
    <>
      <Link
        href="/briefs"
        className="mb-3 inline-flex items-center gap-1 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
      >
        <ArrowLeft className="h-3.5 w-3.5" /> {t("back")}
      </Link>
      <PageHeader
        title={data.name}
        description={t("people", { count: entries.filter((e) => !e.repeats).length })}
        actions={
          <>
            <Button onClick={() => setAdding(emptyEntry())}>
              <Plus className="h-3.5 w-3.5" /> {t("addPerson")}
            </Button>
            {counts.draft + counts.scheduled + counts.calling > 0 && (
              <Button variant="danger" onClick={() => setCancelling(true)}>
                <XCircle className="h-3.5 w-3.5" /> {t("cancelAll")}
              </Button>
            )}
            {again > 0 && (
              <Button loading={busy === "again"} onClick={() => run("again", () => intents.rerunFailed(id))}>
                <RotateCcw className="h-3.5 w-3.5" /> {t("rerunFailed", { count: again })}
              </Button>
            )}
            {counts.draft > 0 && (
              <Button variant="primary" loading={busy === "start"} onClick={start}>
                <Play className="h-3.5 w-3.5" /> {t("start", { count: counts.draft })}
              </Button>
            )}
          </>
        }
      />
      <TestPhaseNotice />

      <Card padded={false} className="overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="border-b text-left text-[11px] uppercase tracking-wide text-[var(--text-dim)]">
              <tr>
                {(["person", "purpose", "when", "status", "result"] as const).map((column) => (
                  <th key={column} className="px-4 py-2.5 font-medium">{t(`columns.${column}`)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {entries.map((entry) => (
                <EntryRow key={entry.id} entry={entry} onOpen={() => setOpen(entry.id)} />
              ))}
            </tbody>
          </table>
        </div>
      </Card>

      {open && <EntryDialog key={open} id={open} onClose={() => setOpen(null)} onChanged={reload} />}

      <Modal
        open={cancelling}
        onClose={() => setCancelling(false)}
        title={t("cancelAll")}
        footer={
          <>
            <Button onClick={() => setCancelling(false)}>{t("keep")}</Button>
            <Button
              variant="danger"
              loading={busy === "cancel"}
              onClick={async () => {
                await run("cancel", () => intents.cancel(id));
                setCancelling(false);
              }}
            >
              {t("cancelAll")}
            </Button>
          </>
        }
      >
        <p className="text-sm">{t("cancelAllHint")}</p>
      </Modal>

      <Modal
        open={adding !== null}
        onClose={closeAdding}
        title={t("addPerson")}
        width="max-w-2xl"
        footer={
          <Button variant="primary" loading={busy === "add"} onClick={() => adding && void add(adding)}>
            {t(similar === null ? "save" : "addAnyway")}
          </Button>
        }
      >
        {similar !== null && (
          <p role="alert" className="mb-3 text-xs text-[var(--warn)]">{t("similar", { who: similar })}</p>
        )}
        {adding && (
          <EntryForm
            value={adding}
            onChange={(entry) => {
              setAdding(entry);
              setSimilar(null);
            }}
          />
        )}
      </Modal>
    </>
  );
}

function When({ entry }: { entry: EntryOut }) {
  const t = useTranslations("b6");
  const format = useFormatter();
  const at = entry.completed_at ?? entry.next_attempt_at ?? entry.run_at;
  if (!at) return <>{entry.status === "draft" ? t("atStart") : "—"}</>;
  return <>{format.dateTime(new Date(at), { dateStyle: "medium", timeStyle: "short" })}</>;
}

function EntryRow({ entry, onOpen }: { entry: EntryOut; onOpen: () => void }) {
  const t = useTranslations("b6");
  return (
    <tr className="border-b align-top last:border-0 hover:bg-[var(--surface-2)]">
      <td className="px-4 py-2.5">
        <button type="button" onClick={onOpen} className="text-left font-medium hover:text-[var(--accent)]">
          {entry.name || entry.phone}
        </button>
        {entry.name && <div className="text-xs text-[var(--text-dim)]">{entry.phone}</div>}
      </td>
      <td className="px-4 py-2.5 text-[var(--text-muted)]">
        {entry.preset ? t(`presets.${entry.preset}`) : "—"}
        {entry.repeats && <div className="text-xs text-[var(--text-dim)]">{t("isRepeat")}</div>}
      </td>
      <td className="whitespace-nowrap px-4 py-2.5 text-[var(--text-muted)]"><When entry={entry} /></td>
      <td className="px-4 py-2.5">
        <StatusBadge status={entry.status} />
        {entry.repeated_by && <div className="mt-1 text-xs text-[var(--text-dim)]">{t("wasRepeated")}</div>}
      </td>
      <td className="min-w-[240px] max-w-[380px] space-y-1 px-4 py-2.5">
        <WhyNot entry={entry} />
        <Result entry={entry} />
      </td>
    </tr>
  );
}

function Result({ entry, full }: { entry: EntryOut; full?: boolean }) {
  const t = useTranslations("b6");
  const { result } = entry;
  if (!result) return null;
  const shown = (value: unknown) =>
    typeof value === "boolean" ? t(value ? "yes" : "no") : Array.isArray(value) ? value.join(", ") : String(value);
  return (
    <div className="space-y-1.5 text-xs leading-relaxed">
      {result.success !== null && entry.status === "done" && (
        <Badge tone={result.success ? "ok" : "warn"}>{t(result.success ? "reached" : "notReached")}</Badge>
      )}
      {result.violations.map((code) => (
        <p key={code} className="font-medium text-[var(--danger)]">
          {t(code === "AUTHORITY" ? "violations.AUTHORITY" : "violations.PRICE_LIMIT")}
        </p>
      ))}
      {result.summary && <p className={full ? "" : "line-clamp-2 text-[var(--text-muted)]"}>{result.summary}</p>}
      {full && result.reason && <p className="text-[var(--text-muted)]">{result.reason}</p>}
      {result.captured.length > 0 && (
        <dl className="space-y-0.5">
          {result.captured.map((value) => (
            <div key={value.name} className="flex gap-2">
              <dt className={`text-[var(--text-dim)] ${full ? "" : "max-w-[180px] truncate"}`}>
                {t.has(`values.${value.name}` as "values.final_price")
                  ? t(`values.${value.name}` as "values.final_price")
                  : value.label}
              </dt>
              <dd className="font-medium">{shown(value.value)}</dd>
            </div>
          ))}
        </dl>
      )}
      {full && result.next_action && <p>{t("nextStep", { text: result.next_action })}</p>}
    </div>
  );
}

function EntryDialog({ id, onClose, onChanged }: { id: string; onClose: () => void; onChanged: () => void }) {
  const t = useTranslations("b6");
  const { data, error, reload } = useAsync(() => intents.entry(id), [id]);
  const { busy, run } = useAction(() => {
    reload();
    onChanged();
  });
  /** With the version it was read at, so a change made meanwhile is not overwritten. */
  const [draft, setDraft] = useState<{ version: number; entry: Entry } | null>(null);

  const save = async () => {
    if (draft && (await run("save", () => intents.update(id, draft.version, draft.entry)))) setDraft(null);
  };
  const button = (action: "cancel" | "run-now" | "rerun", label: string, variant?: "danger" | "primary") => (
    <Button variant={variant} loading={busy === action} disabled={busy !== null}
      onClick={() => void run(action, () => intents.act(id, action))}>
      {label}
    </Button>
  );

  return (
    <Modal
      open
      onClose={onClose}
      title={data ? data.name || data.phone : t("person")}
      width="max-w-2xl"
      footer={
        data &&
        (draft ? (
          <>
            <Button onClick={() => setDraft(null)}>{t("discard")}</Button>
            <Button variant="primary" loading={busy === "save"} onClick={save}>{t("saveChanges")}</Button>
          </>
        ) : (
          <>
            {!OVER.includes(data.status) && button("cancel", t("cancelCall"), "danger")}
            {EDITABLE.includes(data.status) && data.entry && (
              <Button onClick={() => data.entry && setDraft({ version: data.version, entry: data.entry })}>
                {t("edit")}
              </Button>
            )}
            {EDITABLE.includes(data.status) && button("run-now", t("callNow"), "primary")}
            {OVER.includes(data.status) && !data.repeated_by && data.why?.kind !== "refused" && button("rerun", t("callAgain"))}
          </>
        ))
      }
    >
      {draft ? (
        <EntryForm value={draft.entry} onChange={(entry) => setDraft({ ...draft, entry })} />
      ) : data ? (
        <EntryView data={data} />
      ) : error ? (
        <ErrorState message={error} onRetry={reload} />
      ) : (
        <Skeleton className="h-48" />
      )}
    </Modal>
  );
}

function EntryView({ data }: { data: EntryDetail }) {
  const t = useTranslations("b6");
  const format = useFormatter();
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <StatusBadge status={data.status} />
        <span className="text-[var(--text-muted)]">{data.phone}</span>
        <span className="text-[var(--text-dim)]"><When entry={data} /></span>
      </div>
      <WhyNot entry={data} />
      {data.result && (
        <section>
          <SectionTitle>{t("columns.result")}</SectionTitle>
          <Result entry={data} full />
        </section>
      )}
      {data.entry && (data.entry.objective || data.entry.details) && (
        <section>
          <SectionTitle>{t("columns.purpose")}</SectionTitle>
          <p className="whitespace-pre-wrap text-sm">{data.entry.objective}</p>
          <p className="whitespace-pre-wrap text-xs text-[var(--text-muted)]">{data.entry.details}</p>
        </section>
      )}
      {data.attempts.length > 0 && (
        <section>
          <SectionTitle>{t("attempts")}</SectionTitle>
          <ul className="space-y-0.5 text-xs text-[var(--text-muted)]">
            {data.attempts.map((attempt, i) => (
              <li key={i}>
                {format.dateTime(new Date(attempt.at), { dateStyle: "medium", timeStyle: "short" })} ·{" "}
                {attempt.status.replaceAll("_", " ")}
              </li>
            ))}
          </ul>
        </section>
      )}
      {data.transcript.length > 0 && (
        <section>
          <SectionTitle>{t("transcript")}</SectionTitle>
          <ul className="space-y-2 text-sm">
            {data.transcript.map((line, i) => (
              <li key={i} className={line.speaker === "agent" ? "" : "pl-6"}>
                <span className="block text-[11px] text-[var(--text-dim)]">
                  {line.speaker === "agent" ? t("agent") : data.name || t("person")}
                </span>
                <span dir="auto">{line.text}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
