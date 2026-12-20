/**
 * The guided first agent: build it, talk to it, tune it, call a phone.
 *
 * The progress line is on every step so people know how much is left. Every
 * step also links to the dashboard: none of them is a gate.
 */

"use client";

import Link from "next/link";

import { cx } from "@/components/ui";

export const FUNNEL_STEPS = [
  { key: "signup", label: "Sign in" },
  { key: "build", label: "Build" },
  { key: "demo", label: "Talk" },
  { key: "configure", label: "Tune" },
  { key: "trial", label: "Call a phone" },
] as const;

export type StepKey = (typeof FUNNEL_STEPS)[number]["key"];

export function Steps({ current }: { current: StepKey }) {
  const index = FUNNEL_STEPS.findIndex((s) => s.key === current);

  return (
    <nav
      aria-label="Progress"
      className="mx-auto flex w-full max-w-3xl flex-wrap items-center justify-center gap-x-1 gap-y-2 text-xs"
    >
      {FUNNEL_STEPS.map((step, i) => {
        const done = i < index;
        const active = i === index;

        return (
          <div key={step.key} className="flex items-center gap-1">
            <span
              aria-current={active ? "step" : undefined}
              className={cx(
                "rounded-full px-2.5 py-1 transition-colors",
                active && "bg-[var(--accent-soft)] font-medium text-[var(--accent)]",
                done && "text-[var(--text-muted)]",
                !active && !done && "text-[var(--text-dim)]",
              )}
            >
              {step.label}
            </span>
            {i < FUNNEL_STEPS.length - 1 && (
              <span aria-hidden className="text-[var(--border-strong)]">
                ·
              </span>
            )}
          </div>
        );
      })}
    </nav>
  );
}

/** Shared page frame: quiet, centred, no operator chrome. */
export function FunnelPage({
  step,
  title,
  lede,
  children,
  wide,
}: {
  step: StepKey;
  title: string;
  lede?: string;
  children: React.ReactNode;
  wide?: boolean;
}) {
  return (
    <main className="min-h-dvh bg-[var(--bg)] px-6 py-10">
      <title>{`${title} · Voxa AI`}</title>
      <Steps current={step} />
      {step !== "signup" && (
        <p className="mt-4 text-center text-xs">
          <Link
            href="/"
            className="text-[var(--text-muted)] underline-offset-4 hover:text-[var(--text)] hover:underline"
          >
            Go to the dashboard
          </Link>
        </p>
      )}
      <div className={cx("mx-auto mt-14", wide ? "max-w-4xl" : "max-w-xl")}>
        <h1 className="text-balance text-3xl font-semibold tracking-tight text-[var(--text)]">
          {title}
        </h1>
        {lede && (
          <p className="mt-3 text-pretty leading-relaxed text-[var(--text-muted)]">{lede}</p>
        )}
        <div className="mt-10">{children}</div>
      </div>
    </main>
  );
}
