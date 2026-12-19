/** Requests of P4 (`/personal/overnight`). */

import { get, post } from "@/lib/api";

export type Why =
  | "ask"
  | "question"
  | "words_not_found"
  | "unknown"
  | "dismissed"
  | "failed"
  | "no_answer"
  | "stopped"
  | "paused"
  | "spending_cap"
  | "over";

export interface Item {
  id: string;
  title: string;
  /** The user's own words that let it act by itself. */
  permission: string | null;
  status: "pending" | "running" | "done" | "needs_input" | "failed" | "skipped";
  why: Why | null;
  /** Can hold text written by others: plain text only. */
  text: string | null;
  /** Exactly what it would do or did. */
  readback: string | null;
  /** Set while there is something to say yes to. */
  action_hash: string | null;
  allowed: boolean;
}

export interface OvernightList {
  id: string;
  status: "draft" | "pending" | "running" | "done";
  source: "call" | "dashboard";
  created_at: string;
  start_at: string | null;
  report_at: string | null;
  steps: Item[];
}

const O = "/personal/overnight";

export const overnight = {
  list: () => get<OvernightList[]>(O),
  add: (items: string[]) => post<OvernightList>(O, { items }),
  start: (id: string, allow: Record<string, string>) => post<OvernightList>(`${O}/${id}/start`, { allow }),
  stop: (id: string) => post<OvernightList>(`${O}/${id}/stop`),
  allow: (item: Item) => post<OvernightList>(`${O}/items/${item.id}/allow`, { action_hash: item.action_hash }),
  dismiss: (item: Item) => post<OvernightList>(`${O}/items/${item.id}/dismiss`),
};

export const MAX_ITEMS = 10;

export type Group = "done" | "needsYou" | "failed" | "waiting";

/** The parts of the report, in the order they are read. */
export const GROUPS: Group[] = ["needsYou", "done", "failed", "waiting"];

export function groupOf(item: Item): Group {
  if (item.status === "done") return "done";
  if (item.status === "needs_input") return "needsYou";
  return item.status === "pending" || item.status === "running" ? "waiting" : "failed";
}
