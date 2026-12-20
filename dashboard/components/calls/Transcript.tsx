"use client";

/**
 * Conversation transcript.
 *
 * Two details that matter for a multilingual product:
 *
 * - **RTL handling.** Arabic and Hebrew lines are rendered right-to-left with
 *   mirrored alignment, otherwise the transcript is unreadable to a native
 *   reader and looks broken in a demo.
 * - **Interruption markers.** A turn cut short by barge-in is labelled, because
 *   the recorded text is what the caller *heard*, not what was generated —
 *   without the marker a reviewer would think the agent said less than it did.
 */

import { Bot, User, Wrench, Zap } from "lucide-react";
import { useEffect, useRef } from "react";

import { Badge, cx } from "@/components/ui";
import { clockTime, isRtl, latency, latencyTone } from "@/lib/format";
import type { TranscriptEntry } from "@/lib/types";

export function Transcript({
  entries,
  autoScroll = false,
  emptyMessage = "No conversation recorded.",
}: {
  entries: TranscriptEntry[];
  autoScroll?: boolean;
  emptyMessage?: string;
}) {
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (autoScroll) endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [entries.length, autoScroll]);

  if (!entries.length) {
    return (
      <p className="py-10 text-center text-xs text-[var(--text-dim)]">{emptyMessage}</p>
    );
  }

  return (
    <div className="space-y-3">
      {entries.map((entry, index) => {
        if (entry.speaker === "tool") {
          return (
            <div key={index} className="flex items-center gap-2 pl-8 text-xs text-[var(--text-dim)]">
              <Wrench className="h-3 w-3 shrink-0" />
              <span className="font-mono">{entry.tool_name}</span>
              <span className="truncate">→ {entry.text}</span>
            </div>
          );
        }

        const isAgent = entry.speaker === "agent";
        const rtl = isRtl(entry.language);

        return (
          <div
            key={index}
            className={cx("flex gap-2.5", isAgent ? "flex-row" : "flex-row-reverse")}
          >
            <div
              className={cx(
                "mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full",
                isAgent
                  ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                  : "bg-[var(--surface-3)] text-[var(--text-muted)]",
              )}
            >
              {isAgent ? <Bot className="h-3 w-3" /> : <User className="h-3 w-3" />}
            </div>

            <div className={cx("min-w-0 max-w-[80%]", isAgent ? "text-left" : "text-right")}>
              <div
                className={cx(
                  "inline-block max-w-full wrap-anywhere rounded-xl px-3 py-2 text-sm leading-relaxed",
                  isAgent
                    ? "rounded-tl-sm bg-[var(--surface-2)]"
                    : "rounded-tr-sm bg-[var(--accent-soft)]",
                  entry.interrupted && "border border-dashed border-[rgba(251,191,36,0.4)]",
                )}
                dir={rtl ? "rtl" : "ltr"}
              >
                {entry.text || <span className="text-[var(--text-dim)]">(no audio heard)</span>}
              </div>

              <div
                className={cx(
                  "mt-1 flex flex-wrap items-center gap-2 text-[10px] text-[var(--text-dim)]",
                  isAgent ? "justify-start" : "justify-end",
                )}
              >
                <span>{clockTime(entry.timestamp)}</span>
                {entry.interrupted && (
                  <Badge tone="warn" className="text-[10px]">
                    <Zap className="h-2.5 w-2.5" /> interrupted
                  </Badge>
                )}
                {entry.latency_ms != null && entry.latency_ms > 0 && (
                  <span
                    style={{
                      color:
                        latencyTone(entry.latency_ms) === "ok"
                          ? "var(--ok)"
                          : latencyTone(entry.latency_ms) === "warn"
                            ? "var(--warn)"
                            : "var(--danger)",
                    }}
                  >
                    {latency(entry.latency_ms)}
                  </span>
                )}
                {entry.provider && <span>{entry.provider}</span>}
                {entry.language && <span>{entry.language}</span>}
                {entry.confidence != null && entry.confidence < 0.85 && (
                  <span className="text-[var(--warn)]">
                    {Math.round(entry.confidence * 100)}% confidence
                  </span>
                )}
              </div>
            </div>
          </div>
        );
      })}
      <div ref={endRef} />
    </div>
  );
}
