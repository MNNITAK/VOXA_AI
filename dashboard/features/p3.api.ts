/** Requests of P3 (`/personal/reminders`). */

import type { Tone } from "@/components/ui";
import { del, get, post, query } from "@/lib/api";

export interface Reminder {
  id: string;
  kind: "reminder" | "wakeup";
  text: string;
  run_at: string | null;
  recurrence: string | null;
  status: "scheduled" | "dialing" | "in_progress" | "done" | "failed" | "cancelled";
  phone_label: string;
  /** What you said to it on the phone. */
  answer: "done" | "snoozed" | null;
}

/** How its status is shown. */
export const TONE: Record<Reminder["status"], Tone> = {
  scheduled: "neutral",
  dialing: "info",
  in_progress: "info",
  done: "ok",
  failed: "danger",
  cancelled: "neutral",
};

export interface NewReminder {
  kind: Reminder["kind"];
  text: string;
  run_at: string;
  recurrence: string | null;
  phone_id: string | null;
}

const R = "/personal/reminders";

export const reminders = {
  list: (past: boolean) => get<Reminder[]>(`${R}${query({ past })}`),
  add: (body: NewReminder) => post<Reminder>(R, body),
  cancel: (id: string) => del(`${R}/${id}`),
};

/** What the form offers. The assistant can set others on a call. */
export const REPEATS = {
  daily: "FREQ=DAILY",
  weekdays: "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
  weekly: "FREQ=WEEKLY",
} as const;

export type Repeat = keyof typeof REPEATS;

/** Which of them a rule is. Null: another one. */
export function repeatOf(rule: string): Repeat | null {
  return (Object.keys(REPEATS) as Repeat[]).find((key) => REPEATS[key] === rule) ?? null;
}
