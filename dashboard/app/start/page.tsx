/**
 * Step 0 — Landing.
 *
 * Costs nothing to serve and asks for nothing, which is the point: everything
 * before the gate has to earn the signup on its own. The barge-in sample is
 * given its own slot because interruption is the one thing that separates a
 * voice agent from an IVR, and it cannot be conveyed in text.
 */

"use client";

import Link from "next/link";
import { ArrowRight, Mic, PhoneCall, Zap } from "lucide-react";

import { Steps } from "@/components/funnel/Steps";
import { Button } from "@/components/ui";

const SAMPLES = [
  {
    icon: PhoneCall,
    title: "Books an appointment",
    body: "Takes the caller's name, checks whether they are new, offers a slot, and writes it to your contacts.",
  },
  {
    icon: Mic,
    title: "Handles interruption",
    body: "Talk over it mid-sentence and it stops, listens, and picks up your thread — not a script replayed from the top.",
    highlight: true,
  },
  {
    icon: Zap,
    title: "Answers in under a second",
    body: "Fast enough that callers stop noticing it is a machine and simply say what they want.",
  },
];

export default function LandingPage() {
  return (
    <main className="min-h-dvh bg-[var(--bg)] px-6 py-10">
      <Steps current="landing" />

      <section className="mx-auto mt-20 max-w-2xl text-center">
        <h1 className="text-balance text-5xl font-semibold leading-[1.05] tracking-tight text-[var(--text)]">
          A receptionist that never misses a call.
        </h1>
        <p className="mx-auto mt-6 max-w-lg text-pretty text-lg leading-relaxed text-[var(--text-muted)]">
          Give us your website. In under a minute you will be talking to an
          agent that already knows your business — in your browser, before you
          pay anything.
        </p>

        <div className="mt-10 flex items-center justify-center gap-3">
          <Link href="/start/signup">
            <Button>
              Build my agent
              <ArrowRight className="ml-1.5 h-4 w-4" />
            </Button>
          </Link>
        </div>
        <p className="mt-4 text-xs text-[var(--text-dim)]">
          No card. No sales call. Ten free minutes on a real phone number.
        </p>
      </section>

      <section className="mx-auto mt-24 grid max-w-4xl gap-4 sm:grid-cols-3">
        {SAMPLES.map(({ icon: Icon, title, body, highlight }) => (
          <div
            key={title}
            className={
              "rounded-xl border p-5 " +
              (highlight
                ? "border-[var(--accent)]/40 bg-[var(--accent-soft)]"
                : "border-[var(--border)] bg-[var(--surface-1)]")
            }
          >
            <Icon
              className={
                "h-5 w-5 " + (highlight ? "text-[var(--accent)]" : "text-[var(--text-dim)]")
              }
            />
            <h2 className="mt-3 text-sm font-medium text-[var(--text)]">{title}</h2>
            <p className="mt-1.5 text-sm leading-relaxed text-[var(--text-muted)]">{body}</p>
          </div>
        ))}
      </section>

      {/*
        Reserved for pre-rendered sample audio. Deliberately a placeholder
        rather than a fake player: a control that does nothing when clicked is
        worse in a demo than an honest gap.
      */}
      <section className="mx-auto mt-6 max-w-4xl rounded-xl border border-dashed border-[var(--border-strong)] p-5 text-center">
        <p className="text-xs uppercase tracking-widest text-[var(--text-dim)]">
          Sample recordings
        </p>
        <p className="mt-2 text-sm text-[var(--text-muted)]">
          Drop pre-rendered clips here — including the barge-in clip — so the
          page proves itself before anyone signs up.
        </p>
      </section>
    </main>
  );
}
