/**
 * The funnel's spine.
 *
 * Shown on every step so a prospect always knows how much is left — the single
 * cheapest thing you can do to stop someone abandoning a signup. The two
 * dividers are the commercially interesting moments and are labelled as such:
 * the gate (where an account becomes necessary) and the paywall (where money
 * does). Everything before the gate has to be worth doing for someone who never
 * signs up at all.
 */

"use client";

import { cx } from "@/components/ui";

export const FUNNEL_STEPS = [
  { n: 0, key: "landing", label: "Landing" },
  { n: 1, key: "signup", label: "Sign up" },
  { n: 2, key: "build", label: "Auto-build" },
  { n: 3, key: "demo", label: "Browser demo" },
  { n: 4, key: "configure", label: "Configure" },
  { n: 5, key: "trial", label: "Phone trial" },
  { n: 6, key: "buy", label: "Buy" },
  { n: 7, key: "index", label: "Full index" },
] as const;

export type StepKey = (typeof FUNNEL_STEPS)[number]["key"];

/** Rendered immediately before the named step. Kept as a lookup rather than a
 *  field so every entry in FUNNEL_STEPS stays the same shape. */
const DIVIDER_BEFORE: Partial<Record<StepKey, string>> = {
  build: "gate",
  index: "paywall",
};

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
        const divider = DIVIDER_BEFORE[step.key];

        return (
          <div key={step.key} className="flex items-center gap-1">
            {divider && (
              <span className="mr-1 rounded-full border border-dashed border-[var(--border-strong)] px-2 py-0.5 text-[10px] uppercase tracking-widest text-[var(--text-dim)]">
                {divider}
              </span>
            )}
            <span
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
      <Steps current={step} />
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
