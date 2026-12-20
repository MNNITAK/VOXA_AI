"use client";

import { ListChecks, Plus, Search, Trash2 } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Field,
  Input,
  Skeleton,
  Tabs,
  cx,
  useToast,
} from "@/components/ui";
import { personal, toIso, when, type Task } from "@/features/p1.api";
import { useAsync, useDebounced } from "@/lib/hooks";

export default function TasksPage() {
  const t = useTranslations("p1");
  const locale = useLocale();
  const toast = useToast();
  const [status, setStatus] = useState<"open" | "done">("open");
  const [search, setSearch] = useState("");
  const query = useDebounced(search).trim();
  const { data, loading, error, reload } = useAsync(
    async () => ({ ...(await personal.tasks.list(status, query || undefined)), readAt: Date.now() }),
    [status, query],
  );
  const [title, setTitle] = useState("");
  const [due, setDue] = useState("");
  const [busy, setBusy] = useState(false);

  const attempt = async (work: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await work();
      reload();
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : t("failed"), "danger");
      return false;
    } finally {
      setBusy(false);
    }
  };

  const add = async () => {
    if (!title.trim() || busy) return;
    if (await attempt(() => personal.tasks.add(title.trim(), toIso(due)))) {
      setTitle("");
      setDue("");
    }
  };

  const remove = (task: Task) => {
    if (confirm(t("tasks.confirmDelete"))) void attempt(() => personal.tasks.remove(task.id));
  };

  return (
    <>
      <PageHeader title={t("tasks.title")} description={t("tasks.description")} />

      <Card className="mb-4">
        <form
          className="flex flex-wrap items-end gap-3"
          onSubmit={(event) => {
            event.preventDefault();
            void add();
          }}
        >
          <div className="min-w-[220px] flex-1">
            <Field label={t("tasks.what")}>
              <Input value={title} onChange={setTitle} placeholder={t("tasks.example")} />
            </Field>
          </div>
          <Field label={t("tasks.due")}>
            <Input type="datetime-local" value={due} onChange={setDue} />
          </Field>
          <Button type="submit" variant="primary" loading={busy} disabled={!title.trim()}>
            <Plus className="h-3.5 w-3.5" /> {t("tasks.add")}
          </Button>
        </form>
      </Card>

      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <Tabs
          active={status}
          onChange={(id) => setStatus(id as "open" | "done")}
          tabs={[
            { id: "open", label: t("tasks.open") },
            { id: "done", label: t("tasks.done") },
          ]}
        />
        <div className="relative w-full sm:w-64">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-dim)]" />
          <Input className="pl-8" placeholder={t("tasks.search")} value={search} onChange={setSearch} />
        </div>
      </div>

      {loading && !data ? (
        <Skeleton className="h-40" />
      ) : error ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !data?.items.length ? (
        <Card>
          <EmptyState
            icon={<ListChecks className="h-8 w-8" />}
            title={query ? t("nothingFound") : status === "open" ? t("tasks.empty") : t("tasks.noneDone")}
            description={query ? t("otherWords") : t("tasks.emptyHint")}
          />
        </Card>
      ) : (
        <Card padded={false}>
          <ul className="divide-y divide-[var(--border)]">
            {data.items.map((task) => {
              const done = task.status === "done";
              const late = !done && task.due_at !== null && new Date(task.due_at).getTime() < data.readAt;
              return (
                <li key={task.id} className="flex items-center gap-3 px-4 py-3">
                  <input
                    type="checkbox"
                    checked={done}
                    disabled={busy}
                    aria-label={t(done ? "tasks.reopen" : "tasks.finish", { title: task.title })}
                    onChange={() => void attempt(() => personal.tasks.setStatus(task.id, done ? "open" : "done"))}
                  />
                  <div className="min-w-0 flex-1">
                    <p className={cx("break-words text-sm", done && "text-[var(--text-dim)] line-through")}>
                      {task.title}
                    </p>
                    {task.notes && <p className="text-xs text-[var(--text-muted)]">{task.notes}</p>}
                  </div>
                  {task.source !== "dashboard" && <Badge tone="info">{t(`source.${task.source}`)}</Badge>}
                  {task.due_at && <Badge tone={late ? "danger" : "neutral"}>{when(task.due_at, locale)}</Badge>}
                  <Button size="sm" variant="ghost" title={t("delete")} onClick={() => remove(task)}>
                    <Trash2 className="h-3 w-3" />
                  </Button>
                </li>
              );
            })}
          </ul>
        </Card>
      )}
      {data && data.total > data.items.length && (
        <p className="mt-3 text-xs text-[var(--text-dim)]">
          {t("showing", { shown: data.items.length, total: data.total })}
        </p>
      )}
    </>
  );
}
