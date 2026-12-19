"use client";

import { NotebookPen, Pencil, Plus, Search, Trash2 } from "lucide-react";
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
  Modal,
  Skeleton,
  Textarea,
  useToast,
} from "@/components/ui";
import { personal, when, type Note } from "@/features/p1.api";
import { useAsync, useDebounced } from "@/lib/hooks";

type Draft = { id: string | null; title: string; body: string };

export default function NotesPage() {
  const t = useTranslations("p1");
  const locale = useLocale();
  const toast = useToast();
  const [search, setSearch] = useState("");
  const query = useDebounced(search).trim();
  const { data, loading, error, reload } = useAsync(() => personal.notes.list(query || undefined), [query]);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);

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

  const save = () =>
    draft &&
    attempt(
      () =>
        draft.id
          ? personal.notes.update(draft.id, draft.title.trim(), draft.body)
          : personal.notes.add(draft.title.trim(), draft.body),
      t("notes.saved"),
    );

  const remove = (note: Note) => {
    if (confirm(t("notes.confirmDelete"))) void attempt(() => personal.notes.remove(note.id), t("notes.deleted"));
  };

  const add = (
    <Button variant="primary" onClick={() => setDraft({ id: null, title: "", body: "" })}>
      <Plus className="h-3.5 w-3.5" /> {t("notes.add")}
    </Button>
  );

  return (
    <>
      <PageHeader title={t("notes.title")} description={t("notes.description")} actions={add} />

      <Card className="mb-4">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-dim)]" />
          <Input className="pl-8" placeholder={t("notes.search")} value={search} onChange={setSearch} />
        </div>
      </Card>

      {loading && !data ? (
        <Skeleton className="h-40" />
      ) : error ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !data?.items.length ? (
        <Card>
          <EmptyState
            icon={<NotebookPen className="h-8 w-8" />}
            title={query ? t("nothingFound") : t("notes.empty")}
            description={query ? t("otherWords") : t("notes.emptyHint")}
            action={query ? undefined : add}
          />
        </Card>
      ) : (
        <div className="space-y-2">
          {data.items.map((note) => (
            <Card key={note.id}>
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  {note.title && <h2 className="mb-1 text-sm font-semibold">{note.title}</h2>}
                  <p className="whitespace-pre-wrap break-words text-sm">{note.body}</p>
                  <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-[var(--text-dim)]">
                    {when(note.created_at, locale)}
                    {note.source !== "dashboard" && <Badge tone="info">{t(`source.${note.source}`)}</Badge>}
                    {note.tags.map((tag) => (
                      <Badge key={tag}>{tag}</Badge>
                    ))}
                  </div>
                </div>
                <div className="flex shrink-0">
                  <Button
                    size="sm"
                    variant="ghost"
                    title={t("edit")}
                    onClick={() => setDraft({ id: note.id, title: note.title ?? "", body: note.body })}
                  >
                    <Pencil className="h-3 w-3" />
                  </Button>
                  <Button size="sm" variant="ghost" title={t("delete")} onClick={() => remove(note)}>
                    <Trash2 className="h-3 w-3" />
                  </Button>
                </div>
              </div>
            </Card>
          ))}
          {data.total > data.items.length && (
            <p className="text-xs text-[var(--text-dim)]">
              {t("showing", { shown: data.items.length, total: data.total })}
            </p>
          )}
        </div>
      )}

      <Modal
        open={draft !== null}
        onClose={() => setDraft(null)}
        title={draft?.id ? t("notes.edit") : t("notes.add")}
        footer={
          <>
            <Button onClick={() => setDraft(null)}>{t("cancel")}</Button>
            <Button variant="primary" loading={busy} disabled={!draft?.body.trim()} onClick={save}>
              {t("save")}
            </Button>
          </>
        }
      >
        {draft && (
          <div className="space-y-4">
            <Field label={t("notes.heading")}>
              <Input value={draft.title} onChange={(title) => setDraft({ ...draft, title })} />
            </Field>
            <Field label={t("notes.body")} required>
              <Textarea rows={6} value={draft.body} onChange={(body) => setDraft({ ...draft, body })} />
            </Field>
          </div>
        )}
      </Modal>
    </>
  );
}
