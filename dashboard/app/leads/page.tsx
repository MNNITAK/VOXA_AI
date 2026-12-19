"use client";

import { Download, Search, SlidersHorizontal, Target, Upload } from "lucide-react";
import Link from "next/link";
import { useFormatter, useNow, useTranslations } from "next-intl";
import { useRef, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Input,
  Modal,
  Select,
  Skeleton,
  useToast,
} from "@/components/ui";
import { STAGES, TEMPERATURES, leads, type ImportResult } from "@/features/b3.api";
import { STAGE_TONE, Score, ScoringSettings, Why, useNextAction } from "@/features/b3.parts";
import { useAsync, useDebounced } from "@/lib/hooks";

const PAGE = 50;

export default function LeadsPage() {
  const t = useTranslations("b3");
  const format = useFormatter();
  const now = useNow();
  const nextAction = useNextAction();
  const toast = useToast();

  const [search, setSearch] = useState("");
  const [stage, setStage] = useState("");
  const [temperature, setTemperature] = useState("");
  const [sort, setSort] = useState("score");
  const [demo, setDemo] = useState(false);
  const [offset, setOffset] = useState(0);
  const [settings, setSettings] = useState(false);
  const [importing, setImporting] = useState(false);
  const [imported, setImported] = useState<ImportResult | null>(null);
  const file = useRef<HTMLInputElement>(null);

  const term = useDebounced(search).trim();
  const { data, loading, error, reload } = useAsync(
    () =>
      leads.list({
        search: term || undefined,
        stage: stage || undefined,
        temperature: temperature || undefined,
        demo: demo || undefined,
        sort,
        limit: PAGE,
        offset,
      }),
    [term, stage, temperature, demo, sort, offset],
  );
  const items = data?.items ?? [];
  const filtered = Boolean(term || stage || temperature || demo);

  /** Another filter starts at the first page. */
  const filter = <T,>(set: (value: T) => void) => (value: T) => {
    set(value);
    setOffset(0);
  };

  const upload = async (chosen: File) => {
    setImporting(true);
    try {
      setImported(await leads.importCsv(chosen));
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "danger");
    } finally {
      setImporting(false);
    }
  };

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <>
            <Button onClick={() => setSettings(true)}>
              <SlidersHorizontal className="h-3.5 w-3.5" /> {t("settings.open")}
            </Button>
            <a href={leads.exportUrl(demo)} download="leads.csv" className={linkClass}>
              <Download className="h-3.5 w-3.5" /> {t("export")}
            </a>
            <Button variant="primary" loading={importing} onClick={() => file.current?.click()}>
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
                if (chosen) void upload(chosen);
              }}
            />
          </>
        }
      />

      <Card className="mb-4">
        <div className="flex flex-wrap items-center gap-3">
          <div className="relative min-w-[220px] flex-1">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-dim)]" />
            <Input className="pl-8" placeholder={t("search")} value={search} onChange={filter(setSearch)} />
          </div>
          <Select
            label={t("temperature")}
            value={temperature}
            onChange={filter(setTemperature)}
            placeholder={t("allTemperatures")}
            options={TEMPERATURES.map((value) => ({ value, label: t(`temperatures.${value}`) }))}
          />
          <Select
            label={t("stage")}
            value={stage}
            onChange={filter(setStage)}
            placeholder={t("allStages")}
            options={STAGES.map((value) => ({ value, label: t(`stages.${value}`) }))}
          />
          <Select
            label={t("sort.label")}
            value={sort}
            onChange={filter(setSort)}
            options={(["score", "recent"] as const).map((value) => ({ value, label: t(`sort.${value}`) }))}
          />
          <label className="flex cursor-pointer items-center gap-2 text-xs text-[var(--text-muted)]">
            <input type="checkbox" checked={demo} onChange={(e) => filter(setDemo)(e.target.checked)} />
            {t("demo")}
          </label>
        </div>
      </Card>

      {loading && !data ? (
        <div className="space-y-2">
          {Array.from({ length: 6 }).map((_, i) => (
            <Skeleton key={i} className="h-14" />
          ))}
        </div>
      ) : error ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !items.length ? (
        <Card>
          <EmptyState
            icon={<Target className="h-8 w-8" />}
            title={filtered ? t("noMatch") : t("empty")}
            description={filtered ? t("noMatchHint") : t("emptyHint")}
          />
        </Card>
      ) : (
        <Card padded={false} className="overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="border-b text-left text-[11px] uppercase tracking-wide text-[var(--text-dim)]">
                <tr>
                  {(["lead", "score", "why", "stage", "next", "last"] as const).map((column) => (
                    <th key={column} className="px-4 py-2.5 font-medium">{t(`columns.${column}`)}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {items.map((lead) => (
                  <tr key={lead.id} className="border-b last:border-0 hover:bg-[var(--surface-2)]">
                    <td className="px-4 py-2.5">
                      <Link href={`/leads/${lead.id}`} className="block font-medium hover:text-[var(--accent)]">
                        {lead.name || lead.phone}
                      </Link>
                      {lead.name && <div className="text-xs text-[var(--text-dim)]">{lead.phone}</div>}
                    </td>
                    <td className="whitespace-nowrap px-4 py-2.5"><Score lead={lead} /></td>
                    <td className="min-w-[200px] px-4 py-2.5"><Why lead={lead} limit={3} /></td>
                    <td className="px-4 py-2.5">
                      <Badge tone={STAGE_TONE[lead.stage]}>{t(`stages.${lead.stage}`)}</Badge>
                    </td>
                    <td className="max-w-[260px] px-4 py-2.5 text-[var(--text-muted)]">
                      {nextAction(lead) || "—"}
                    </td>
                    <td className="whitespace-nowrap px-4 py-2.5 text-[var(--text-muted)]">
                      {lead.last_interaction_at
                        ? format.relativeTime(new Date(lead.last_interaction_at), now)
                        : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {data && data.total > PAGE && (
        <div className="mt-3 flex items-center justify-between text-xs text-[var(--text-dim)]">
          <span>
            {t("range", { from: offset + 1, to: offset + items.length, total: data.total })}
          </span>
          <span className="flex gap-2">
            <Button size="sm" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
              {t("previous")}
            </Button>
            <Button size="sm" disabled={offset + PAGE >= data.total} onClick={() => setOffset(offset + PAGE)}>
              {t("nextPage")}
            </Button>
          </span>
        </div>
      )}

      {settings && <ScoringSettings onClose={() => setSettings(false)} />}

      <Modal
        open={imported !== null}
        onClose={() => setImported(null)}
        title={t("import.done")}
        footer={<Button onClick={() => setImported(null)}>{t("close")}</Button>}
      >
        {imported && (
          <div className="space-y-3 text-sm">
            <p>{t("import.result", { created: imported.created, updated: imported.updated })}</p>
            {imported.rejected.length > 0 && (
              <>
                <p>{t("import.rejected", { count: imported.rejected.length })}</p>
                <ul className="max-h-60 space-y-1 overflow-y-auto text-xs text-[var(--text-muted)]">
                  {imported.rejected.map((item) => (
                    <li key={item.row}>{t("import.row", { row: String(item.row), error: item.error })}</li>
                  ))}
                </ul>
              </>
            )}
          </div>
        )}
      </Modal>
    </>
  );
}

const linkClass =
  "inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] " +
  "bg-[var(--surface-3)] px-3.5 py-2 text-sm font-medium transition-colors hover:bg-[var(--border-strong)]";
