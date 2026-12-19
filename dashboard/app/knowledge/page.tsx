"use client";

import { BookOpen, Plus, RefreshCw, Trash2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { useId, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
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
  Tabs,
  Textarea,
  useToast,
  type Tone,
} from "@/components/ui";
import { knowledge, type FactSheet, type Faq, type SearchAnswer, type Source } from "@/features/b1.api";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import type { Agent } from "@/lib/types";

const TONES: Record<Source["status"], Tone> = {
  pending: "info",
  processing: "info",
  ready: "ok",
  failed: "danger",
};

/** Runs an action, says when it fails, and is true while it runs. */
function useAction() {
  const t = useTranslations("b1");
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await action();
    } catch (error) {
      toast(error instanceof Error ? error.message : t("failed"), "danger");
    } finally {
      setBusy(false);
    }
  };
  return { busy, run, toast };
}

function AgentSelect({
  agents,
  value,
  onChange,
  label,
  placeholder,
}: {
  agents: Agent[];
  value: string;
  onChange: (value: string) => void;
  label: string;
  placeholder: string;
}) {
  return (
    <Select
      label={label}
      value={value}
      onChange={onChange}
      placeholder={placeholder}
      options={agents.map((a) => ({ value: a.id, label: a.name }))}
    />
  );
}

export default function KnowledgePage() {
  const t = useTranslations("b1");
  // A source is read in the background within seconds.
  const { data: sources, loading, error, reload } = useAsync(knowledge.list, [], { pollMs: 5000 });
  const agents = useAsync(() => api.agents.list(), []).data ?? [];
  const [adding, setAdding] = useState(false);

  const { busy, run, toast } = useAction();

  const addSample = () =>
    run(async () => {
      await knowledge.addSample();
      toast(t("sources.sampleAdded"), "ok");
      reload();
    });

  const addButton = (
    <Button variant="primary" onClick={() => setAdding(true)}>
      <Plus className="h-3.5 w-3.5" /> {t("add")}
    </Button>
  );

  return (
    <>
      <PageHeader title={t("title")} description={t("description")} actions={addButton} />

      <div className="space-y-4">
        <Card>
          <CardHeader title={t("sources.title")} subtitle={t("sources.subtitle")} />
          {loading && !sources ? (
            <Skeleton className="h-32" />
          ) : error && !sources ? (
            <ErrorState message={error} onRetry={reload} />
          ) : !sources?.length ? (
            <EmptyState
              icon={<BookOpen className="h-8 w-8" />}
              title={t("sources.empty")}
              description={t("sources.emptyHint")}
              action={
                <>
                  <div className="flex flex-wrap justify-center gap-2">
                    {addButton}
                    <Button loading={busy} onClick={addSample}>
                      {t("sources.sample")}
                    </Button>
                  </div>
                  <p className="max-w-md text-xs text-[var(--text-dim)]">{t("sources.sampleHint")}</p>
                </>
              }
            />
          ) : (
            <ul className="divide-y">
              {sources.map((source) => (
                <SourceRow
                  key={source.id}
                  source={source}
                  agent={agents.find((a) => a.id === source.agent_id)?.name}
                  onChange={reload}
                />
              ))}
            </ul>
          )}
        </Card>

        <AskCard agents={agents} />
        <FactsCard agents={agents} />
      </div>

      <Modal open={adding} onClose={() => setAdding(false)} title={t("form.title")}>
        <AddForm
          agents={agents}
          onClose={() => setAdding(false)}
          onAdded={() => {
            setAdding(false);
            reload();
          }}
        />
      </Modal>
    </>
  );
}

function SourceRow({
  source,
  agent,
  onChange,
}: {
  source: Source;
  agent?: string;
  onChange: () => void;
}) {
  const t = useTranslations("b1");
  const { busy, run, toast } = useAction();
  const title = source.title;

  const refresh = () =>
    run(async () => {
      await knowledge.refresh(source.id);
      toast(t("sources.refreshing"), "ok");
      onChange();
    });

  const remove = () => {
    if (!confirm(t("sources.confirmRemove", { title }))) return;
    run(async () => {
      await knowledge.remove(source.id);
      toast(t("sources.removed"), "ok");
      onChange();
    });
  };

  return (
    <li className="flex flex-wrap items-center justify-between gap-3 py-3">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <span className="min-w-0 break-words text-sm font-medium">{title}</span>
          <Badge>{t(`kind.${source.kind}`)}</Badge>
          <Badge tone={TONES[source.status]}>{t(`status.${source.status}`)}</Badge>
        </div>
        <p className="mt-0.5 break-all text-xs text-[var(--text-muted)]">
          {source.agent_id ? (agent ?? source.agent_id) : t("everyAgent")}
          {source.status === "ready" && ` · ${t("sources.passages", { count: source.chunk_count })}`}
          {source.url && source.url !== title && ` · ${source.url}`}
        </p>
        {source.error && <p className="mt-1 text-xs text-[var(--danger)]">{source.error}</p>}
      </div>
      <div className="flex items-center gap-1">
        {(source.kind === "url" || source.status === "failed") && (
          <Button
            size="sm"
            variant="ghost"
            title={t("sources.refresh", { title })}
            disabled={busy || source.status === "pending" || source.status === "processing"}
            onClick={refresh}
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </Button>
        )}
        <Button
          size="sm"
          variant="ghost"
          title={t("sources.remove", { title })}
          disabled={busy}
          onClick={remove}
        >
          <Trash2 className="h-3.5 w-3.5" />
        </Button>
      </div>
    </li>
  );
}

const EMPTY_FAQ: Faq = { question: "", answer: "" };

function AddForm({
  agents,
  onAdded,
  onClose,
}: {
  agents: Agent[];
  onAdded: () => void;
  onClose: () => void;
}) {
  const t = useTranslations("b1");
  const { busy, run, toast } = useAction();
  const fileId = useId();
  const [kind, setKind] = useState<Source["kind"]>("file");
  const [agent, setAgent] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [url, setUrl] = useState("");
  const [name, setName] = useState(t("form.faqName"));
  const [items, setItems] = useState<Faq[]>([EMPTY_FAQ]);

  const complete = items.filter((i) => i.question.trim() && i.answer.trim());
  const ready = { file: file !== null, url: url.trim() !== "", faq: complete.length > 0 && name.trim() !== "" }[kind];
  const change = (at: number, part: Partial<Faq>) =>
    setItems(items.map((item, i) => (i === at ? { ...item, ...part } : item)));

  const submit = () =>
    run(async () => {
      const agentId = agent || null;
      if (kind === "file" && file) await knowledge.upload(file, agentId);
      else if (kind === "url") await knowledge.addUrl(url.trim(), agentId);
      else await knowledge.addFaq(name.trim(), complete, agentId);
      toast(t(kind === "faq" ? "form.faqAdded" : "form.added"), "ok");
      onAdded();
    });

  return (
    <form
      className="space-y-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) submit();
      }}
    >
      <Tabs
        active={kind}
        onChange={(id) => setKind(id as Source["kind"])}
        tabs={(["file", "url", "faq"] as const).map((id) => ({ id, label: t(`form.${id}`) }))}
      />

      {kind === "file" && (
        <div className="space-y-1.5">
          <label htmlFor={fileId} className="block text-xs font-medium text-[var(--text-muted)]">
            {t("form.file")}
          </label>
          <input
            id={fileId}
            type="file"
            accept=".pdf,.docx,.txt,.md,.html,.htm"
            aria-describedby={`${fileId}-hint`}
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            className="w-full text-sm text-[var(--text-muted)] file:mr-3 file:cursor-pointer file:rounded-lg file:border-0 file:bg-[var(--surface-3)] file:px-3 file:py-2 file:text-sm file:text-[var(--text)]"
          />
          <p id={`${fileId}-hint`} className="text-xs leading-relaxed text-[var(--text-dim)]">
            {t("form.fileHint")}
          </p>
        </div>
      )}

      {kind === "url" && (
        <Field label={t("form.address")} hint={t("form.addressHint")}>
          <Input value={url} onChange={setUrl} placeholder="https://www.example.in/fees" />
        </Field>
      )}

      {kind === "faq" && (
        <>
          <Field label={t("form.name")}>
            <Input value={name} onChange={setName} />
          </Field>
          {items.map((item, at) => (
            <div key={at} className="space-y-2 rounded-lg border p-3">
              <Field label={t("form.question")}>
                <Input value={item.question} onChange={(question) => change(at, { question })} />
              </Field>
              <Field label={t("form.answer")}>
                <Textarea rows={2} value={item.answer} onChange={(answer) => change(at, { answer })} />
              </Field>
              {items.length > 1 && (
                <Button
                  size="sm"
                  variant="ghost"
                  title={t("form.removeItem")}
                  onClick={() => setItems(items.filter((_, i) => i !== at))}
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </Button>
              )}
            </div>
          ))}
          <Button size="sm" onClick={() => setItems([...items, EMPTY_FAQ])}>
            <Plus className="h-3.5 w-3.5" /> {t("form.more")}
          </Button>
        </>
      )}

      <Field label={t("form.agent")}>
        <AgentSelect
          agents={agents}
          value={agent}
          onChange={setAgent}
          label={t("form.agent")}
          placeholder={t("everyAgent")}
        />
      </Field>

      <div className="flex justify-end gap-2 pt-1">
        <Button onClick={onClose}>{t("cancel")}</Button>
        <Button type="submit" variant="primary" loading={busy} disabled={!ready}>
          {t("add")}
        </Button>
      </div>
    </form>
  );
}

function AskCard({ agents }: { agents: Agent[] }) {
  const t = useTranslations("b1");
  const { busy, run } = useAction();
  const [question, setQuestion] = useState("");
  const [agent, setAgent] = useState("");
  const [answer, setAnswer] = useState<SearchAnswer | null>(null);

  return (
    <Card>
      <CardHeader title={t("ask.title")} subtitle={t("ask.subtitle")} />
      <form
        className="flex flex-col gap-2 sm:flex-row"
        onSubmit={(e) => {
          e.preventDefault();
          const asked = question.trim();
          if (asked) run(async () => setAnswer(await knowledge.ask(asked, agent || null)));
        }}
      >
        <Input
          label={t("ask.title")}
          value={question}
          onChange={setQuestion}
          placeholder={t("ask.placeholder")}
          className="flex-1"
        />
        <div className="sm:w-48">
          <AgentSelect
            agents={agents}
            value={agent}
            onChange={setAgent}
            label={t("ask.agent")}
            placeholder={t("everyAgent")}
          />
        </div>
        <Button type="submit" variant="primary" loading={busy} disabled={!question.trim()}>
          {t("ask.button")}
        </Button>
      </form>

      <div role="status" className="space-y-2">
        {answer && (
          <>
            <p className="mt-4">
              <Badge tone={answer.grounded ? "ok" : "warn"}>
                {t(answer.grounded ? "ask.grounded" : "ask.notGrounded")}
              </Badge>
            </p>
            {!answer.grounded && answer.passages.length > 0 && (
              <p className="text-xs text-[var(--text-dim)]">{t("ask.nearest")}</p>
            )}
            {answer.passages.map((passage, i) => (
              <div key={i} className="rounded-lg border bg-[var(--surface-2)] p-3">
                <p className="text-xs text-[var(--text-dim)]">
                  {[passage.source_title, passage.heading].filter(Boolean).join(" · ")}
                </p>
                <p className="mt-1 whitespace-pre-wrap break-words text-sm">{passage.text}</p>
              </div>
            ))}
          </>
        )}
      </div>
    </Card>
  );
}

function FactsCard({ agents }: { agents: Agent[] }) {
  const t = useTranslations("b1");
  const [agent, setAgent] = useState("");
  const { data, error, loading, reload } = useAsync(
    async () => (agent ? knowledge.factSheet(agent) : null),
    [agent],
  );

  return (
    <Card>
      <CardHeader title={t("facts.title")} subtitle={t("facts.subtitle")} />
      <div className="space-y-3">
        <Field label={t("facts.agent")}>
          <AgentSelect
            agents={agents}
            value={agent}
            onChange={setAgent}
            label={t("facts.agent")}
            placeholder={t("facts.choose")}
          />
        </Field>
        {agent &&
          (error ? (
            <ErrorState message={error} onRetry={reload} />
          ) : loading || data?.agent_id !== agent ? (
            <Skeleton className="h-40" />
          ) : (
            <FactsEditor key={agent} initial={data} />
          ))}
      </div>
    </Card>
  );
}

function FactsEditor({ initial }: { initial: FactSheet }) {
  const t = useTranslations("b1");
  const { busy, run, toast } = useAction();
  const [sheet, setSheet] = useState(initial);
  const [text, setText] = useState(initial.draft);

  const save = (draft: string, approve: boolean) =>
    run(async () => {
      const saved = await knowledge.saveFactSheet(sheet.agent_id, draft, approve);
      setSheet(saved);
      setText(saved.draft);
      toast(t(approve ? "facts.approved" : "facts.saved"), "ok");
    });

  const takeOut = () =>
    run(async () => {
      await knowledge.saveFactSheet(sheet.agent_id, "", true);
      // The text stays here as a draft.
      setSheet(await knowledge.saveFactSheet(sheet.agent_id, text, false));
      toast(t("facts.takenOut"), "ok");
    });

  const write = () => {
    if (text.trim() && !confirm(t("facts.confirmReplace"))) return;
    run(async () => {
      const saved = await knowledge.draftFactSheet(sheet.agent_id);
      setSheet(saved);
      setText(saved.draft);
      toast(t("facts.drafted"), "ok");
    });
  };

  const changed = text.trim() !== (sheet.approved ?? "");

  return (
    <>
      <div className="flex flex-wrap gap-2">
        <Badge tone={sheet.approved ? "ok" : "neutral"}>
          {t(sheet.approved ? "facts.inUse" : "facts.notInUse")}
        </Badge>
        {sheet.approved && changed && <Badge tone="warn">{t("facts.changed")}</Badge>}
      </div>
      <Field label={t("facts.text")} hint={t("facts.hint")}>
        <Textarea rows={10} value={text} onChange={setText} />
      </Field>
      <div className="flex flex-wrap justify-end gap-2">
        <Button loading={busy} onClick={write}>
          {t("facts.write")}
        </Button>
        {sheet.approved && (
          <Button disabled={busy} onClick={takeOut}>
            {t("facts.takeOut")}
          </Button>
        )}
        <Button disabled={busy || text === sheet.draft} onClick={() => save(text, false)}>
          {t("facts.save")}
        </Button>
        <Button
          variant="primary"
          disabled={busy || !changed || !text.trim()}
          onClick={() => save(text, true)}
        >
          {t("facts.approve")}
        </Button>
      </div>
    </>
  );
}
