"use client";

import { AlarmClock, BellRing, ListChecks, Phone } from "lucide-react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, ButtonLink, Card, CardHeader, ErrorState, Skeleton, useToast } from "@/components/ui";
import { AssistantPanel } from "@/features/assistant-panel";
import { isToday, personal, time, when, type Task } from "@/features/p1.api";
import { TONE, reminders } from "@/features/p3.api";
import { api } from "@/lib/api";
import { statusTone } from "@/lib/format";
import { useAsync, type AsyncState } from "@/lib/hooks";

const STATUSES = [
  "scheduled",
  "queued",
  "dialing",
  "ringing",
  "in_progress",
  "completed",
  "no_answer",
  "busy",
  "failed",
  "canceled",
  "declined",
  "transferred",
] as const;

async function todaysReminders() {
  const [upcoming, past] = await Promise.all([reminders.list(false), reminders.list(true)]);
  return [...upcoming, ...past]
    .filter((r) => isToday(r.run_at) && r.status !== "cancelled")
    .sort((a, b) => Date.parse(a.run_at ?? "") - Date.parse(b.run_at ?? ""));
}

async function todaysTasks() {
  const now = Date.now();
  const { items, total } = await personal.tasks.list("open");
  // What was due before today is still to be done.
  const due = items.filter((task) => task.due_at && (isToday(task.due_at) || Date.parse(task.due_at) < now));
  return { due, more: total - due.length, now };
}

async function todaysCalls() {
  const { items } = await api.calls.list({ limit: 100 });
  return items.filter((call) => isToday(call.started_at ?? call.scheduled_at ?? call.created_at));
}

export default function TodayPage() {
  const t = useTranslations("p1.today");
  const kinds = useTranslations("p3");
  const tasksText = useTranslations("p1");
  const locale = useLocale();
  const toast = useToast();
  const ringing = useAsync(todaysReminders, []);
  const tasks = useAsync(todaysTasks, []);
  const calls = useAsync(todaysCalls, []);
  const [busy, setBusy] = useState(false);

  const finish = async (task: Task) => {
    setBusy(true);
    try {
      await personal.tasks.setStatus(task.id, "done");
      tasks.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : tasksText("failed"), "danger");
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <PageHeader title={t("title")} description={t("description")} />
      <div className="mb-5">
        <AssistantPanel />
      </div>
      <div className="grid grid-cols-[minmax(0,1fr)] gap-4 lg:grid-cols-2">
        <Section
          title={t("reminders")}
          icon={<BellRing className="h-4 w-4" />}
          href="/personal/reminders"
          state={ringing}
          empty={!ringing.data?.length && t("noReminders")}
        >
          {ringing.data?.map((reminder) => (
            <Row
              key={reminder.id}
              icon={reminder.kind === "wakeup" && <AlarmClock className="h-3.5 w-3.5" />}
              at={reminder.run_at && time(reminder.run_at, locale)}
              badge={
                <Badge tone={TONE[reminder.status]}>
                  {kinds(reminder.answer ? `answer.${reminder.answer}` : `status.${reminder.status}`)}
                </Badge>
              }
            >
              {reminder.text || kinds(`kind.${reminder.kind}`)}
            </Row>
          ))}
        </Section>

        <Section
          title={t("tasks")}
          icon={<ListChecks className="h-4 w-4" />}
          href="/personal/tasks"
          state={tasks}
          empty={!tasks.data?.due.length && t("noTasks")}
          footer={!!tasks.data?.more && t("more", { count: tasks.data.more })}
        >
          {tasks.data?.due.map((task) => (
            <Row
              key={task.id}
              icon={
                <input
                  type="checkbox"
                  checked={false}
                  disabled={busy}
                  aria-label={tasksText("tasks.finish", { title: task.title })}
                  onChange={() => void finish(task)}
                />
              }
              badge={
                task.due_at && (
                  <Badge tone={Date.parse(task.due_at) < (tasks.data?.now ?? 0) ? "danger" : "neutral"}>
                    {isToday(task.due_at) ? time(task.due_at, locale) : when(task.due_at, locale)}
                  </Badge>
                )
              }
            >
              {task.title}
            </Row>
          ))}
        </Section>

        <div className="lg:col-span-2">
          <Section
            title={t("calls")}
            icon={<Phone className="h-4 w-4" />}
            href="/calls"
            state={calls}
            empty={!calls.data?.length && t("noCalls")}
          >
            {calls.data?.map((call) => {
              const status = STATUSES.find((known) => known === call.status) ?? "other";
              return (
                <Row
                  key={call.id}
                  at={time(call.started_at ?? call.scheduled_at ?? call.created_at, locale)}
                  badge={<Badge tone={statusTone(call.status)}>{t(`status.${status}`)}</Badge>}
                >
                  <Link href={`/calls/${call.id}`} className="hover:text-[var(--accent)]">
                    {call.phone_number
                      ? `${t(call.direction === "inbound" ? "inbound" : "outbound")} · ${call.phone_number}`
                      : t("browserCall")}
                  </Link>
                  {call.summary && (
                    <span className="block truncate text-xs text-[var(--text-muted)]">{call.summary}</span>
                  )}
                </Row>
              );
            })}
          </Section>
        </div>
      </div>
    </>
  );
}

/** One list of the day. Each loads, fails and retries on its own. */
function Section({
  title,
  icon,
  href,
  state,
  empty,
  footer,
  children,
}: {
  title: string;
  icon: ReactNode;
  href: string;
  state: Pick<AsyncState<unknown>, "data" | "error" | "loading" | "reload">;
  /** Said instead of the list when there is nothing in it. */
  empty: string | false;
  footer?: string | false;
  children: ReactNode;
}) {
  const t = useTranslations("p1.today");
  return (
    <Card>
      <CardHeader
        title={title}
        icon={icon}
        action={
          <ButtonLink href={href} size="sm">
            {t("all")}
          </ButtonLink>
        }
      />
      {state.loading && !state.data ? (
        <Skeleton className="h-20" />
      ) : state.error ? (
        <ErrorState message={state.error} onRetry={state.reload} />
      ) : empty ? (
        <p className="text-sm text-[var(--text-muted)]">{empty}</p>
      ) : (
        <ul className="divide-y divide-[var(--border)]">{children}</ul>
      )}
      {footer && <p className="mt-3 text-xs text-[var(--text-dim)]">{footer}</p>}
    </Card>
  );
}

function Row({
  icon,
  at,
  badge,
  children,
}: {
  icon?: ReactNode;
  at?: string | null;
  badge?: ReactNode;
  children: ReactNode;
}) {
  return (
    <li className="flex items-center gap-3 py-2.5">
      {at && <span className="w-20 shrink-0 text-xs tabular-nums text-[var(--text-muted)]">{at}</span>}
      {icon}
      <div className="min-w-0 flex-1 break-words text-sm">{children}</div>
      {badge}
    </li>
  );
}
