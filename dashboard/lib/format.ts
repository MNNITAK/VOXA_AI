/** Display formatters shared across the dashboard. */

import type { Tone } from "@/components/ui";

export function duration(seconds: number): string {
  if (!seconds || seconds < 1) return "—";
  const mins = Math.floor(seconds / 60);
  const secs = Math.round(seconds % 60);
  return mins ? `${mins}m ${secs}s` : `${secs}s`;
}

export function money(value: number, digits = 2): string {
  if (!value) return "$0.00";
  // Sub-cent amounts are common per-call; showing $0.00 would look broken.
  if (value < 0.01) return `$${value.toFixed(4)}`;
  return `$${value.toFixed(digits)}`;
}

export function compact(value: number): string {
  if (Math.abs(value) >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (Math.abs(value) >= 1_000) return `${(value / 1_000).toFixed(1)}k`;
  return String(Math.round(value));
}

export function percent(fraction: number, digits = 0): string {
  return `${(fraction * 100).toFixed(digits)}%`;
}

export function latency(ms: number): string {
  if (!ms) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`;
}

export function relativeTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "—";

  const diff = Date.now() - then;
  const mins = Math.floor(diff / 60_000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days}d ago`;
  return new Date(iso).toLocaleDateString();
}

export function dateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function clockTime(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function titleCase(value: string | null | undefined): string {
  if (!value) return "—";
  return value.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

/** Map a call status onto a badge tone. */
export function statusTone(status: string): Tone {
  switch (status) {
    case "completed":
    case "transferred":
      return "ok";
    case "in_progress":
    case "dialing":
    case "ringing":
      return "info";
    case "failed":
      return "danger";
    case "no_answer":
    case "busy":
    case "declined":
    case "canceled":
      return "warn";
    case "queued":
    case "scheduled":
      return "accent";
    default:
      return "neutral";
  }
}

export function outcomeTone(outcome: string): Tone {
  switch (outcome) {
    case "goal_achieved":
      return "ok";
    case "transferred_to_human":
    case "callback_requested":
    case "partial":
      return "info";
    case "not_interested":
    case "unreachable":
      return "warn";
    default:
      return "neutral";
  }
}

export function sentimentTone(sentiment: string): Tone {
  switch (sentiment) {
    case "positive":
      return "ok";
    case "negative":
      return "danger";
    case "mixed":
      return "warn";
    default:
      return "neutral";
  }
}

/** Latency thresholds that actually matter on a phone call. */
export function latencyTone(ms: number): Tone {
  if (!ms) return "neutral";
  if (ms < 800) return "ok"; // feels conversational
  if (ms < 1500) return "warn"; // noticeable pause
  return "danger"; // callers start saying "hello?"
}

/** Locales that must render right-to-left in the transcript view. */
export function isRtl(language: string | null | undefined): boolean {
  return Boolean(language && /^(ar|he|fa|ur)/i.test(language));
}
