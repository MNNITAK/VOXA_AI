/** Requests of the scheduled calls pages (`/api/v1/intent-batches`). */

import { get, post, put, query, request } from "@/lib/api";

export const PRESETS = ["pickup_ready", "bargain", "payment_reminder", "console", "survey", "custom"] as const;
export type PresetId = (typeof PRESETS)[number];

/** Prices are strings, so that no digit is lost on the way. */
export interface Price {
  side: "buyer" | "seller";
  target: string;
  limit: string;
}

/** One person to call, and why. */
export interface Entry {
  phone: string;
  name: string | null;
  preset: PresetId;
  objective: string | null;
  details: string | null;
  facts: Record<string, string>;
  questions: string[];
  language: string | null;
  price: Price | null;
  may_agree: boolean;
  may_promise: string[];
  never_say: string[];
  run_at: string | null;
  max_duration_s: number;
}

export type Counts = Record<"draft" | "scheduled" | "calling" | "done" | "failed" | "cancelled", number>;

export interface Batch {
  id: string;
  name: string;
  agent_id: string;
  created_at: string;
  counts: Counts;
}

export interface RowResult {
  index: number;
  /** `similar`: not added, as it looks like a changed version of `brief_id`. */
  status: "created" | "duplicate" | "similar" | "rejected";
  like: string | null;
  brief_id: string | null;
  batch_id: string | null;
  error: string | null;
}

export type Status =
  | "draft" | "scheduled" | "dialing" | "in_progress" | "paused" | "done" | "failed" | "cancelled" | "missed";

export interface EntryOut {
  id: string;
  version: number;
  status: Status;
  /** Null for a call that was not made with this form. */
  entry: Entry | null;
  phone: string;
  name: string | null;
  preset: PresetId | null;
  run_at: string | null;
  next_attempt_at: string | null;
  attempts_made: number;
  completed_at: string | null;
  why: { kind: "put_off" | "waiting" | "refused" | "failed"; codes: string[]; retry_at: string | null } | null;
  result: {
    success: boolean | null;
    outcome: string;
    summary: string;
    reason: string;
    next_action: string | null;
    violations: string[];
    captured: Array<{ name: string; label: string; value: unknown }>;
  } | null;
  call_id: string | null;
  repeats: string | null;
  repeated_by: string | null;
}

export interface EntryDetail extends EntryOut {
  transcript: Array<{ speaker: "agent" | "user"; text: string }>;
  attempts: Array<{ at: string; status: string; error: string | null }>;
}

export interface ImportedRow {
  row: number;
  entry: Entry | null;
  error: string | null;
}

const B = "/intent-batches";

export const intents = {
  list: (limit: number, offset: number) =>
    get<{ items: Batch[]; total: number }>(`${B}${query({ limit, offset })}`),
  create: (body: {
    name: string; agent_id: string; entries: Entry[]; start: boolean; retries: number; idempotency_key: string;
    /** Indexes of entries that are other calls although they look like one on a list. */
    allow_similar: number[];
  }) => post<{ batch: Batch | null; items: RowResult[] }>(B, body),
  add: (id: string, entries: Entry[], start: boolean, allow_similar: number[] = []) =>
    post<{ batch: Batch; items: RowResult[] }>(`${B}/${id}/entries`, { entries, start, allow_similar }),
  get: (id: string) => get<Batch & { entries: EntryOut[] }>(`${B}/${id}`),
  start: (id: string) => post<RowResult[]>(`${B}/${id}/start`),
  cancel: (id: string) => post<unknown>(`${B}/${id}/cancel`),
  rerunFailed: (id: string) => post<unknown>(`${B}/${id}/rerun-failed`),
  entry: (id: string) => get<EntryDetail>(`${B}/entries/${id}`),
  update: (id: string, version: number, entry: Entry) =>
    put<EntryDetail>(`${B}/entries/${id}`, { version, entry }),
  /** One call. These are the routes of every call brief. */
  act: (id: string, action: "cancel" | "run-now" | "rerun") => post<unknown>(`/briefs/${id}/${action}`),
  readCsv: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<ImportedRow[]>(`${B}/import`, { method: "POST", body: form });
  },
  templateUrl: `/api/proxy${B}/template`,
};

export function emptyEntry(): Entry {
  return {
    phone: "", name: null, preset: "pickup_ready", objective: null, details: null, facts: {}, questions: [],
    language: null, price: null, may_agree: false, may_promise: [], never_say: [], run_at: null, max_duration_s: 300,
  };
}
