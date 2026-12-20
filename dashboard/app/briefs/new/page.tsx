"use client";

import { ArrowLeft, ChevronDown, ChevronRight, Plus, Trash2, Upload } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useRef, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Button, Card, CardHeader, ErrorState, Field, Input, Select, useToast } from "@/components/ui";
import { emptyEntry, intents, type Entry } from "@/features/b6.api";
import { EntryForm, TestPhaseNotice } from "@/features/b6.parts";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

interface Row {
  key: number;
  entry: Entry;
  open: boolean;
  error?: string;
  /** A call on a list that this one looks like, and whether it is another call all the same. */
  like?: { who: string; list: string | null };
  allowed?: boolean;
}

export default function NewCallsPage() {
  const t = useTranslations("b6");
  const toast = useToast();
  const router = useRouter();
  const agents = useAsync(() => api.agents.list(), []);

  const [name, setName] = useState("");
  const [agentId, setAgentId] = useState("");
  const [retries, setRetries] = useState("1");
  const [rows, setRows] = useState<Row[]>([{ key: 0, entry: emptyEntry(), open: true }]);
  const [unread, setUnread] = useState<Array<{ row: number; error: string }>>([]);
  const [busy, setBusy] = useState<"save" | "start" | "import" | null>(null);
  /** The list, once part of it was accepted and the rest needs correcting. */
  const [batchId, setBatchId] = useState<string | null>(null);
  const nextKey = useRef(1);
  const file = useRef<HTMLInputElement>(null);
  /** Sent with the list, so that a second click finds the first one. */
  const idempotencyKey = useRef("");

  const agent = agentId || agents.data?.[0]?.id || "";
  const change = (key: number, changes: Partial<Row>) =>
    setRows((all) => all.map((row) => (row.key === key ? { ...row, ...changes } : row)));
  const add = (entries: Entry[], open: boolean) =>
    setRows((all) => [...all, ...entries.map((entry) => ({ key: nextKey.current++, entry, open }))]);
  const fail = (err: unknown) => toast(err instanceof Error ? err.message : String(err), "danger");

  const readFile = async (chosen: File) => {
    setBusy("import");
    try {
      const read = await intents.readCsv(chosen);
      const entries = read.flatMap((row) => (row.entry ? [row.entry] : []));
      setUnread(read.flatMap((row) => (row.error ? [{ row: row.row, error: row.error }] : [])));
      // The empty form the page opens with is in the way now.
      setRows((all) => all.filter((row) => row.entry.phone));
      add(entries, false);
      toast(t("import.read", { count: entries.length }), entries.length ? "ok" : "warn");
    } catch (err) {
      fail(err);
    } finally {
      setBusy(null);
    }
  };

  const submit = async (start: boolean) => {
    setBusy(start ? "start" : "save");
    try {
      const entries = rows.map((row) => row.entry);
      const allowed = rows.flatMap((row, i) => (row.allowed ? [i] : []));
      idempotencyKey.current ||= crypto.randomUUID();
      const { batch, items } = batchId
        ? await intents.add(batchId, entries, start, allowed)
        : await intents.create({
            name: name.trim() || t("defaultName"), agent_id: agent, entries, start, retries: Number(retries),
            idempotency_key: idempotencyKey.current, allow_similar: allowed,
          });
      const wrong = new Map(items.filter((i) => i.status === "rejected").map((i) => [i.index, i.error ?? ""]));
      const similar = new Map(items.filter((i) => i.status === "similar").map((i) => [i.index, i]));
      const twice = items.filter((i) => i.status === "duplicate");
      if (twice.length) toast(t("duplicates", { count: twice.length }), "warn");
      const list = batch?.id ?? twice.find((i) => i.batch_id)?.batch_id;
      if (!wrong.size && !similar.size && list) {
        router.push(`/briefs/${list}`);
        return;
      }
      if (batch) setBatchId(batch.id);
      setRows(
        rows.flatMap((row, i) => {
          const like = similar.get(i);
          return wrong.has(i) || like
            ? [{
                ...row,
                open: true,
                error: wrong.get(i),
                like: like && { who: like.like ?? "", list: like.batch_id },
              }]
            : [];
        }),
      );
      const left = wrong.size + similar.size;
      toast(t("someRejected", { count: left, added: items.length - left - twice.length }), "danger");
    } catch (err) {
      fail(err);
    }
    setBusy(null);
  };

  return (
    <>
      <Link
        href={batchId ? `/briefs/${batchId}` : "/briefs"}
        className="mb-3 inline-flex items-center gap-1 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
      >
        <ArrowLeft className="h-3.5 w-3.5" /> {batchId ? t("backToList") : t("back")}
      </Link>
      <PageHeader
        title={t("new")}
        description={t("newHint")}
        actions={
          <>
            <a href={intents.templateUrl} download="calls.csv" className="self-center text-xs text-[var(--accent)] hover:underline">
              {t("import.template")}
            </a>
            <Button loading={busy === "import"} disabled={busy !== null} onClick={() => file.current?.click()}>
              <Upload className="h-3.5 w-3.5" /> {t("import.button")}
            </Button>
            <input
              ref={file}
              type="file"
              accept=".csv,text/csv"
              className="hidden"
              aria-label={t("import.button")}
              onChange={(e) => {
                const chosen = e.target.files?.[0];
                e.target.value = ""; // the same file can be chosen again
                if (chosen) void readFile(chosen);
              }}
            />
          </>
        }
      />
      <TestPhaseNotice />

      {!batchId && (
        <Card className="mb-4">
          {agents.error && <ErrorState message={agents.error} onRetry={agents.reload} />}
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label={t("listName")}>
              <Input value={name} placeholder={t("defaultName")} onChange={setName} />
            </Field>
            <Field
              label={t("agent")}
              error={agents.data && !agents.data.length ? t("noAgent") : undefined}
            >
              <Select
                value={agent}
                onChange={setAgentId}
                options={(agents.data ?? []).map((a) => ({ value: a.id, label: a.name }))}
              />
            </Field>
            <Field label={t("retries")} hint={t("retriesHint")}>
              <Select
                value={retries}
                onChange={setRetries}
                options={["0", "1", "2", "3"].map((n) => ({ value: n, label: n }))}
              />
            </Field>
          </div>
        </Card>
      )}

      {unread.length > 0 && (
        <Card className="mb-4">
          <CardHeader title={t("import.unread", { count: unread.length })} subtitle={t("import.unreadHint")} />
          <ul className="max-h-40 space-y-1 overflow-y-auto text-xs text-[var(--text-muted)]">
            {unread.map((item) => (
              <li key={item.row}>{t("import.row", { row: String(item.row), error: item.error })}</li>
            ))}
          </ul>
        </Card>
      )}

      <div className="space-y-3">
        {rows.map((row) => (
          <Card key={row.key}>
            <div className={`flex items-center justify-between gap-3 ${row.open ? "mb-4" : ""}`}>
              <button
                type="button"
                aria-expanded={row.open}
                onClick={() => change(row.key, { open: !row.open })}
                className="flex min-w-0 flex-1 items-center gap-2 text-left text-sm font-medium"
              >
                {row.open ? <ChevronDown className="h-4 w-4 shrink-0" /> : <ChevronRight className="h-4 w-4 shrink-0" />}
                <span className="truncate">{row.entry.name || row.entry.phone || t("person")}</span>
                <span className="truncate text-xs font-normal text-[var(--text-dim)]">
                  {t(`presets.${row.entry.preset}`)}
                </span>
              </button>
              <Button
                size="sm"
                variant="ghost"
                title={t("remove")}
                onClick={() => setRows((all) => all.filter((other) => other.key !== row.key))}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            </div>
            {row.error && <p role="alert" className="mb-3 text-xs text-[var(--danger)]">{row.error}</p>}
            {row.like && (
              <div role="alert" className="mb-3 space-y-1.5 text-xs text-[var(--warn)]">
                <p>
                  {t("similar", { who: row.like.who })}{" "}
                  {row.like.list && (
                    <Link href={`/briefs/${row.like.list}`} target="_blank" className="underline">
                      {t("openList")}
                    </Link>
                  )}
                </p>
                <label className="flex cursor-pointer items-center gap-2">
                  <input
                    type="checkbox"
                    checked={row.allowed ?? false}
                    onChange={(e) => change(row.key, { allowed: e.target.checked })}
                  />
                  {t("anotherCall")}
                </label>
              </div>
            )}
            {row.open && <EntryForm value={row.entry} onChange={(entry) => change(row.key, { entry })} />}
          </Card>
        ))}
      </div>

      <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
        <Button onClick={() => add([emptyEntry()], true)}>
          <Plus className="h-3.5 w-3.5" /> {t("addPerson")}
        </Button>
        <span className="flex flex-wrap gap-2">
          <Button
            loading={busy === "save"}
            disabled={busy !== null || !rows.length || !agent}
            onClick={() => void submit(false)}
          >
            {t("save")}
          </Button>
          <Button
            variant="primary"
            loading={busy === "start"}
            disabled={busy !== null || !rows.length || !agent}
            onClick={() => void submit(true)}
          >
            {t("saveAndStart", { count: rows.length })}
          </Button>
        </span>
      </div>
      <p className="mt-2 text-right text-xs text-[var(--text-dim)]">{t("startHint")}</p>
    </>
  );
}
