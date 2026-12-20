"use client";

/**
 * The personal assistant, at the top of the home page and of its own section:
 * how to call it, have it call now, and what it will ring about next.
 */

import { AlarmClock, BellRing, ListChecks, MoonStar, NotebookPen, Phone, PhoneIncoming, Sun } from "lucide-react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useState, type ReactNode } from "react";

import { Skeleton, cx } from "@/components/ui";
import { get, post } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

import { inbound } from "./b8.api";
import { personal, when } from "./p1.api";
import { reminders } from "./p3.api";

const SHORTCUTS = [
  { key: "reminders", href: "/personal/reminders", Icon: BellRing },
  { key: "wakeups", href: "/personal/reminders", Icon: AlarmClock },
  { key: "notes", href: "/personal/notes", Icon: NotebookPen },
  { key: "tasks", href: "/personal/tasks", Icon: ListChecks },
  { key: "overnight", href: "/personal/overnight", Icon: MoonStar },
  { key: "daily", href: "/personal/settings", Icon: Sun },
] as const;

const BUTTON =
  "inline-flex min-h-11 items-center justify-center gap-2 rounded-full px-5 py-2.5 text-sm font-semibold transition-colors disabled:opacity-60";
const SUN = "bg-[var(--sun)] text-[var(--sun-ink)] hover:bg-[var(--sun-hover)]";
const OUTLINE = "border border-[var(--border-strong)] text-white hover:bg-white/10";

/** `+918071582859` as people read it: `+91 80715 82859`. */
const spaced = (e164: string) => e164.replace(/^\+91(\d{5})(\d{5})$/, "+91 $1 $2");

async function whatIsNext() {
  const [planned, tasks] = await Promise.all([reminders.list(false), personal.tasks.list("open")]);
  const [next] = planned
    .filter((item) => item.status === "scheduled" && item.run_at)
    .sort((a, b) => Date.parse(a.run_at ?? "") - Date.parse(b.run_at ?? ""));
  return { next, tasks: tasks.total };
}

export function AssistantPanel({ shortcuts }: { shortcuts?: boolean }) {
  const t = useTranslations("home.assistant");
  const line = useAsync(inbound.get, []);
  const ready = line.data?.phone_verified && line.data.has_pin;

  return (
    <section aria-label={t("shortcuts")} className="overflow-hidden rounded-3xl border bg-[var(--surface-1)]">
      <div className="night dawn grid gap-8 p-6 sm:p-8 lg:grid-cols-[minmax(0,1fr)_300px] lg:items-center">
        <div className="min-w-0">
          <h2 className="text-2xl font-bold leading-tight tracking-tight sm:text-3xl">
            {ready ? t("hello") : t("meet")}
          </h2>
          <p className="mt-3 max-w-xl text-[15px] leading-relaxed text-[var(--text-muted)]">
            {line.data && !ready ? t("setupBody") : t("body")}
          </p>
          <div className="mt-6">
            {line.loading && !line.data ? (
              <Skeleton className="h-11 w-56 rounded-full opacity-20" />
            ) : !line.data ? (
              <button type="button" onClick={line.reload} className={cx(BUTTON, OUTLINE)}>
                {t("retry")}
              </button>
            ) : !ready ? (
              <Link href="/personal/settings" className={cx(BUTTON, SUN)}>
                {line.data.phone_verified ? t("setPin") : t("verify")}
              </Link>
            ) : (
              <Talk number={line.data.number} business={!!line.data.agent_id} />
            )}
          </div>
        </div>
        <NextUp />
      </div>

      {shortcuts && (
        <ul className="grid grid-cols-2 gap-px bg-[var(--border)] sm:grid-cols-3 xl:grid-cols-6">
          {SHORTCUTS.map(({ key, href, Icon }) => (
            <li key={key} className="min-w-0 bg-[var(--surface-1)]">
              <Link href={href} className="block h-full p-4 transition-colors hover:bg-[var(--sun-soft)]">
                <span className="grid h-9 w-9 place-items-center rounded-xl bg-[var(--sun-soft)] text-[var(--sun-ink)]">
                  <Icon aria-hidden className="h-[18px] w-[18px]" />
                </span>
                <span className="mt-3 block text-sm font-semibold">{t(key)}</span>
                <span className="mt-0.5 block text-xs leading-relaxed text-[var(--text-muted)]">
                  {t(`${key}Body`)}
                </span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

interface Asked {
  id: string;
  status: string;
}

/** Both directions: you call it, or it calls you. */
function Talk({ number, business }: { number: string | null; business: boolean }) {
  const t = useTranslations("home.assistant");
  const [state, setState] = useState<"idle" | "busy" | "calling" | "waiting">("idle");
  const [briefId, setBriefId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (state !== "calling" || !briefId) return;
    // Accepted is not yet ringing: the network may still refuse it.
    const check = setTimeout(async () => {
      const brief = await get<Asked>(`/briefs/${briefId}`).catch(() => null);
      if (brief?.status !== "failed") return;
      setState("idle");
      setError(t("callFailed"));
    }, 6_000);
    const done = setTimeout(() => setState("idle"), 30_000);
    return () => {
      clearTimeout(check);
      clearTimeout(done);
    };
  }, [state, briefId, t]);

  const callMe = async () => {
    setState("busy");
    setError(null);
    try {
      const brief = await post<Asked>("/personal/call-me");
      if (brief.status === "failed") throw new Error(t("callFailed"));
      setBriefId(brief.id);
      // No free line, or outside the hours for calls: it stays on the schedule.
      setState(brief.status === "scheduled" ? "waiting" : "calling");
    } catch (cause) {
      setState("idle");
      setError(cause instanceof Error ? cause.message : t("callFailed"));
    }
  };

  return (
    <>
      <div className="flex flex-wrap gap-3">
        {number && (
          <a href={`tel:${number}`} className={cx(BUTTON, SUN)}>
            <Phone aria-hidden className="h-4 w-4" /> {t("callIt", { number: spaced(number) })}
          </a>
        )}
        <button type="button" onClick={() => void callMe()} disabled={state === "busy" || state === "calling"} className={cx(BUTTON, OUTLINE)}>
          <PhoneIncoming aria-hidden className={cx("h-4 w-4", state === "calling" && "ringing")} /> {t("callMe")}
        </button>
      </div>
      <p role="status" className={cx("mt-3 text-[13px]", error ? "text-[var(--warn)]" : "text-[var(--text-muted)]")}>
        {error ?? (state === "calling" ? t("calling") : state === "waiting" ? t("waiting") : number && t(business ? "pinStar" : "pin"))}
      </p>
    </>
  );
}

function NextUp() {
  const t = useTranslations("home.assistant");
  const kinds = useTranslations("p3");
  const locale = useLocale();
  const { data } = useAsync(whatIsNext, [], { pollMs: 60_000 });
  if (!data) return null;
  const { next, tasks } = data;

  return (
    <div className="rounded-2xl bg-white p-5 text-[#14272a] shadow-xl">
      <h3 className="text-[13px] font-semibold text-[#4b5c5e]">{t("next")}</h3>
      {next ? (
        <Entry href="/personal/reminders" icon={next.kind === "wakeup" ? <AlarmClock /> : <BellRing />}>
          <span className="block break-words font-semibold">{next.text || kinds(`kind.${next.kind}`)}</span>
          <span className="block text-[13px] text-[#4b5c5e]">{next.run_at && when(next.run_at, locale)}</span>
        </Entry>
      ) : (
        <Entry href="/personal/reminders" icon={<BellRing />}>
          <span className="block text-[13px] text-[#4b5c5e]">{t("nothing")}</span>
          <span className="block font-semibold">{t("addFirst")}</span>
        </Entry>
      )}
      <Entry href="/personal/tasks" icon={<ListChecks />}>
        <span className="font-semibold">{t("openTasks", { count: tasks })}</span>
      </Entry>
    </div>
  );
}

function Entry({ href, icon, children }: { href: string; icon: ReactNode; children: ReactNode }) {
  return (
    <Link href={href} className="mt-4 flex items-center gap-3 rounded-lg text-sm hover:underline">
      <span
        aria-hidden
        className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-[#fff1d2] text-[#2b1c00] [&>svg]:h-[18px] [&>svg]:w-[18px]"
      >
        {icon}
      </span>
      <span className="min-w-0">{children}</span>
    </Link>
  );
}
