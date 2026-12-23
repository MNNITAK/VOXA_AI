/**
 * The one thing on screen during a browser call.
 *
 * Everything the caller needs to know is carried by the orb itself — whether it
 * is listening, thinking or talking, and how loudly. Reading state off a shape
 * is faster than reading a label, and it leaves the page quiet enough that the
 * conversation is the content.
 *
 * Rendered with layered CSS rather than canvas: the whole thing is four divs
 * and a transform driven by one number, which keeps it smooth on a laptop that
 * is simultaneously encoding audio.
 */

"use client";

import { cx } from "@/components/ui";
import type { CallPhase } from "@/lib/useWebCall";

const COPY: Record<CallPhase, string> = {
  idle: "Tap to talk",
  permission: "Allow microphone access",
  connecting: "Connecting…",
  listening: "Listening",
  thinking: "Thinking",
  speaking: "Speaking",
  ended: "Call ended",
  error: "Something went wrong",
};

export function VoiceOrb({
  phase,
  level,
  bargedIn,
  onStart,
  className,
}: {
  phase: CallPhase;
  /** 0–1 loudness, drives the bloom while the agent speaks. */
  level: number;
  bargedIn: boolean;
  onStart: () => void;
  className?: string;
}) {
  const live = phase === "listening" || phase === "thinking" || phase === "speaking";
  const clickable = phase === "idle" || phase === "ended" || phase === "error";

  // Only the agent's own voice inflates the orb. While it is listening the
  // level belongs to nobody it can measure, so the orb rests and breathes
  // instead — an orb that reacted to room noise would look broken.
  const bloom = phase === "speaking" ? level : 0;

  return (
    <div className={cx("flex flex-col items-center gap-8", className)}>
      <button
        type="button"
        onClick={clickable ? onStart : undefined}
        disabled={!clickable}
        aria-label={clickable ? "Start call" : COPY[phase]}
        className={cx(
          "voice-orb relative grid h-56 w-56 place-items-center rounded-full transition-transform duration-300",
          live ? "is-live" : "is-idle",
          clickable && "cursor-pointer hover:scale-[1.03] active:scale-[0.99]",
          !clickable && "cursor-default",
        )}
        style={{ transform: `scale(${1 + bloom * 0.12})` }}
      >
        {/* Outer bloom — the part that actually reads as "voice". */}
        <span
          aria-hidden
          className="absolute inset-0 rounded-full blur-2xl transition-opacity duration-200"
          style={{
            background:
              "radial-gradient(circle, var(--accent) 0%, rgba(99,102,241,0) 68%)",
            opacity: live ? 0.35 + bloom * 0.55 : 0.16,
          }}
        />

        {/* Breathing ring. Present whenever the call is live, so a silent
            listening state still looks alive rather than frozen. */}
        <span
          aria-hidden
          className={cx(
            "absolute inset-6 rounded-full border",
            live ? "border-[var(--accent)]/40" : "border-[var(--border-strong)]",
            phase === "listening" && "animate-[breathe_3.2s_ease-in-out_infinite]",
            phase === "thinking" && "animate-[spin_2.4s_linear_infinite] border-dashed",
          )}
        />

        {/* Core. */}
        <span
          aria-hidden
          className={cx(
            "orb-core absolute inset-12 rounded-full transition-colors duration-300",
            live
              ? "bg-[var(--accent)]/18 ring-1 ring-[var(--accent)]/50"
              : "bg-[var(--surface-3)] ring-1 ring-[var(--border-strong)]",
          )}
          style={{ transform: `scale(${1 + bloom * 0.18})` }}
        />

        {/* Barge-in flash: proof the caller can interrupt, which is the single
            hardest thing to convey about a voice agent in a screenshot. */}
        <span
          aria-hidden
          className={cx(
            "absolute inset-2 rounded-full border-2 transition-opacity duration-300",
            bargedIn
              ? "border-[var(--warn)] opacity-100"
              : "border-transparent opacity-0",
          )}
        />

        <span className="orb-label relative text-sm font-medium tracking-wide text-[var(--text-muted)]">
          {phase === "idle" ? "Talk" : ""}
        </span>
      </button>

      <div className="flex h-6 items-center gap-2">
        <span
          className={cx(
            "text-sm tracking-wide transition-colors",
            phase === "error" ? "text-[var(--danger)]" : "text-[var(--text-muted)]",
          )}
        >
          {COPY[phase]}
        </span>
        {bargedIn && (
          <span className="rounded-full bg-[var(--warn)]/15 px-2 py-0.5 text-xs font-medium text-[var(--warn)]">
            interrupted
          </span>
        )}
      </div>
    </div>
  );
}
