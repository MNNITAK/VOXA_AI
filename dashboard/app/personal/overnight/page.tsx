"use client";

import { MoonStar } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Field,
  Skeleton,
  Textarea,
  useToast,
} from "@/components/ui";
import { when } from "@/features/p1.api";
import { MAX_ITEMS, OUTCOMES, overnight, type Item, type OvernightList } from "@/features/p4.api";
import { useAsync } from "@/lib/hooks";

const TONE = {
  sent: "ok",
  unknown: "warn",
  waiting: "warn",
  looked_up: "info",
  not_done: "danger",
  to_do: "neutral",
} as const;
const REFRESH_MS = 10_000;

type Attempt = (work: () => Promise<unknown>) => Promise<boolean>;

export default function OvernightPage() {
  const t = useTranslations("p4");
  const toast = useToast();
  const { data, loading, error, reload } = useAsync(() => overnight.list(), []);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);

  const working = data?.some((list) => list.status === "pending" || list.status === "running") ?? false;
  useEffect(() => {
    if (!working) return;
    const timer = setInterval(reload, REFRESH_MS);
    return () => clearInterval(timer);
  }, [working, reload]);

  const attempt: Attempt = async (work) => {
    setBusy(true);
    try {
      await work();
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : t("failedToSave"), "danger");
      return false;
    } finally {
      setBusy(false);
      reload();
    }
  };

  const lines = text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const tooMany = lines.length > MAX_ITEMS;

  return (
    <>
      <PageHeader title={t("title")} description={t("description")} />

      <Card className="mb-4">
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void attempt(() => overnight.add(lines)).then((ok) => ok && setText(""));
          }}
        >
          <Field label={t("what")} hint={tooMany ? t("tooMany", { max: MAX_ITEMS }) : t("oneEach")}>
            <Textarea value={text} onChange={setText} rows={4} placeholder={t("example")} />
          </Field>
          <div className="mt-3">
            <Button type="submit" variant="primary" loading={busy} disabled={!lines.length || tooMany}>
              {t("check")}
            </Button>
          </div>
        </form>
      </Card>

      {loading && !data ? (
        <Skeleton className="h-40" />
      ) : error && !data ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !data?.length ? (
        <Card>
          <EmptyState icon={<MoonStar className="h-8 w-8" />} title={t("empty")} description={t("emptyHint")} />
        </Card>
      ) : (
        <div className="space-y-4">
          {data.map((list) =>
            list.status === "draft" ? (
              <Draft key={list.id} list={list} busy={busy} attempt={attempt} />
            ) : (
              <Report key={list.id} list={list} busy={busy} attempt={attempt} />
            ),
          )}
        </div>
      )}
    </>
  );
}

/** What each task would do. Whatever sends or changes something needs a tick of its own. */
function Draft({ list, busy, attempt }: { list: OvernightList; busy: boolean; attempt: Attempt }) {
  const t = useTranslations("p4");
  const [ticked, setTicked] = useState<string[]>([]);

  const start = () => {
    const allow = Object.fromEntries(
      list.steps.filter((s) => s.action_hash && ticked.includes(s.id)).map((s) => [s.id, s.action_hash as string]),
    );
    void attempt(() => overnight.start(list.id, allow));
  };

  return (
    <Card>
      <h2 className="text-sm font-semibold">{t("draft.title")}</h2>
      <p className="mb-3 text-xs text-[var(--text-muted)]">{t("draft.hint")}</p>
      <ul className="divide-y divide-[var(--border)]">
        {list.steps.map((item) => (
          <li key={item.id} className="py-3 text-sm">
            <p className="break-words font-medium">{item.title}</p>
            {item.action_hash ? (
              <label className="mt-1.5 flex items-start gap-2">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={ticked.includes(item.id)}
                  onChange={(event) =>
                    setTicked((now) => (event.target.checked ? [...now, item.id] : now.filter((id) => id !== item.id)))
                  }
                />
                <span className="min-w-0">
                  <span className="whitespace-pre-wrap break-words">{item.readback}</span>
                  <span className="block text-xs text-[var(--text-muted)]">
                    {t(ticked.includes(item.id) ? "draft.willDo" : "draft.willAsk")}
                  </span>
                </span>
              </label>
            ) : (
              <p className="mt-1 text-xs text-[var(--text-muted)]">
                {t(item.readback ? "draft.looksUp" : "draft.unclear")}
              </p>
            )}
          </li>
        ))}
      </ul>
      <div className="mt-3 flex gap-2">
        <Button variant="primary" loading={busy} onClick={start}>
          {t("draft.start")}
        </Button>
        <Button variant="ghost" disabled={busy} onClick={() => void attempt(() => overnight.stop(list.id))}>
          {t("draft.discard")}
        </Button>
      </div>
    </Card>
  );
}

function Report({ list, busy, attempt }: { list: OvernightList; busy: boolean; attempt: Attempt }) {
  const t = useTranslations("p4");
  const locale = useLocale();
  const active = list.status !== "done";

  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold">{when(list.start_at ?? list.created_at, locale)}</h2>
          <p className="text-xs text-[var(--text-muted)]">
            {t(`source.${list.source}`)}
            {active && list.report_at && ` · ${t("reportAt", { time: when(list.report_at, locale) })}`}
          </p>
        </div>
        {active && (
          <Button size="sm" disabled={busy} onClick={() => void attempt(() => overnight.stop(list.id))}>
            {t("stop")}
          </Button>
        )}
      </div>
      {OUTCOMES.map((group) => {
        const items = list.steps.filter((item) => item.outcome === group);
        return (
          items.length > 0 && (
            <section key={group} className="mt-4">
              <Badge tone={TONE[group]}>
                {t(`group.${group}`)} · {items.length}
              </Badge>
              {group !== "sent" && group !== "unknown" && (
                <p className="mt-1 text-xs text-[var(--text-muted)]">{t("nothingSent")}</p>
              )}
              <ul className="mt-1 divide-y divide-[var(--border)]">
                {items.map((item) => (
                  <Row key={item.id} item={item} busy={busy} attempt={attempt} />
                ))}
              </ul>
            </section>
          )
        );
      })}
    </Card>
  );
}

function Row({ item, busy, attempt }: { item: Item; busy: boolean; attempt: Attempt }) {
  const t = useTranslations("p4");
  return (
    <li className="py-2.5 text-sm">
      <p className="break-words font-medium">{item.title}</p>
      {item.why && <p className="mt-0.5 text-[var(--text-muted)]">{t(`why.${item.why}`)}</p>}
      {item.text && <p className="mt-1 whitespace-pre-wrap break-words">{item.text}</p>}
      {item.readback && (item.action_hash || item.allowed) && (
        <p className="mt-1 whitespace-pre-wrap break-words rounded-lg border px-3 py-2">{item.readback}</p>
      )}
      {item.permission && item.permission !== item.title && (
        <p className="mt-1 text-xs text-[var(--text-dim)]">{t("youSaid", { words: item.permission })}</p>
      )}
      {(item.action_hash || item.status === "needs_input") && (
        <div className="mt-2 flex gap-2">
          {item.action_hash && (
            <Button
              size="sm"
              variant="primary"
              disabled={busy}
              onClick={() => void attempt(() => overnight.allow(item))}
            >
              {t("allow")}
            </Button>
          )}
          {item.status === "needs_input" && (
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => void attempt(() => overnight.dismiss(item))}>
              {t("dismiss")}
            </Button>
          )}
        </div>
      )}
    </li>
  );
}
