/**
 * Orb plus transcript — the whole browser-call experience, in one piece.
 *
 * Shared by the standalone tester (`/try/[agentId]`) and the funnel's demo step
 * so the two cannot drift. A demo that quietly rots while the internal tester
 * keeps working is the classic failure here, and the only reliable defence is
 * that they are the same component.
 */

"use client";

import { useEffect, useRef } from "react";

import { VoiceOrb } from "@/components/voice/VoiceOrb";
import { Button, cx } from "@/components/ui";
import { useWebCall } from "@/lib/useWebCall";

export function CallPanel({
  agentId,
  agentName,
  onEnded,
}: {
  agentId: string;
  agentName?: string;
  /** Called once a call has finished, so a funnel step can offer "next". */
  onEnded?: () => void;
}) {
  const { phase, error, transcript, level, bargedIn, start, hangUp } = useWebCall(agentId);
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: "smooth" });
  }, [transcript]);

  useEffect(() => {
    if (phase === "ended") onEnded?.();
  }, [phase, onEnded]);

  const live = phase === "listening" || phase === "thinking" || phase === "speaking";

  return (
    <div className="flex flex-col items-center gap-8">
      <VoiceOrb phase={phase} level={level} bargedIn={bargedIn} onStart={start} />

      {error && <p className="max-w-sm text-center text-sm text-[var(--danger)]">{error}</p>}

      {phase === "idle" && (
        <p className="max-w-xs text-center text-sm text-[var(--text-dim)]">
          Your browser will ask for the microphone. Speak naturally — you can
          interrupt at any time.
        </p>
      )}

      {live && (
        <Button variant="ghost" onClick={hangUp}>
          End call
        </Button>
      )}

      {transcript.length > 0 && (
        <div
          ref={scrollRef}
          className="max-h-72 w-full max-w-2xl space-y-3 overflow-y-auto rounded-xl border border-[var(--border)] bg-[var(--surface-1)] p-5"
        >
          {transcript.map((line) => (
            <div
              key={line.id}
              className={cx(
                "flex flex-col gap-1",
                line.role === "user" ? "items-end" : "items-start",
              )}
            >
              <span className="text-[10px] font-medium uppercase tracking-widest text-[var(--text-dim)]">
                {line.role === "user" ? "You" : agentName ?? "Agent"}
              </span>
              <p
                className={cx(
                  "max-w-[80%] rounded-lg px-3 py-2 text-sm leading-relaxed",
                  line.role === "user"
                    ? "bg-[var(--surface-3)] text-[var(--text)]"
                    : "bg-[var(--accent-soft)] text-[var(--text)]",
                  // Interim speech is dimmed rather than hidden: watching it
                  // firm up is what makes the agent feel like it is listening.
                  line.interim && "opacity-55",
                )}
              >
                {line.text}
              </p>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
