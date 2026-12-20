/** Requests of the leads pages (`/api/v1/leads`). */

import { get, patch, post, put, query, request } from "@/lib/api";

export const STAGES = ["new", "contacted", "qualified", "booked", "won", "lost"] as const;
export const TEMPERATURES = ["hot", "warm", "cold"] as const;
export const SIGNALS = [
  "intent", "timeline", "budget", "authority", "urgency", "engagement", "sentiment",
] as const;

export type Stage = (typeof STAGES)[number];
export type Temperature = (typeof TEMPERATURES)[number];
export type Signal = (typeof SIGNALS)[number];
export type Override = "no_answer" | "not_interested" | "booked" | "opted_out";
export type NextStep =
  | "do_not_call" | "confirm_booking" | "leave" | "try_other_time" | "call_again" | "call_now"
  | "answer_objection" | "follow_up" | "nurture";
export type FollowUpState = "active" | "paused" | "parked" | "stopped";

/** Where a score came from. Empty for a lead that has none. */
export interface Breakdown {
  points?: Partial<Record<Signal | "objections", number>>;
  objections?: string[];
  overrides?: Override[];
  no_answer_streak?: number;
  /** Null: the next action was agreed in the conversation. */
  next?: NextStep | null;
}

export interface Lead {
  id: string;
  contact_id: string;
  name: string | null;
  phone: string;
  stage: Stage;
  tags: string[];
  score: number | null;
  temperature: Temperature | null;
  why: string | null;
  next_action: string | null;
  breakdown: Breakdown;
  followup_state: FollowUpState;
  interactions: number;
  last_interaction_at: string | null;
}

export interface LeadDetail extends Lead {
  notes: string;
  lost_reason: string | null;
  /** When the next automatic call is planned. */
  next_followup_at: string | null;
  auto_recalls_total: number;
  /** The workspace calls leads again by itself. Off until the owner turns it on. */
  followup_enabled: boolean;
  /** The latest automatic call, planned or over. */
  followup: {
    rule: "hot_recall" | "warm_sequence";
    step: number;
    status: "scheduled" | "done" | "skipped" | "superseded";
    due_at: string | null;
    brief_id: string | null;
    reason: string | null;
  } | null;
  do_not_call: boolean;
}

export interface FollowUpPolicy {
  enabled: boolean;
  hot_recall_after_h: number;
  hot_recall_max: number;
  warm_gap_days: number[];
  warm_max: number;
  total_max: number;
}

export interface TimelineItem {
  at: string;
  kind: "call" | "score" | "brief" | "stage" | "note";
  ref_id: string | null;
  title: string;
  detail: string | null;
}

export type Weights = Record<Signal | "objection" | "objections_max", number>;

export interface LeadPolicy {
  scoring: { weights: Weights; hot_from: number; warm_from: number };
  followup: FollowUpPolicy;
}

export interface ImportResult {
  created: number;
  updated: number;
  rejected: Array<{ row: number; error: string }>;
}

export const leads = {
  list: (params: {
    search?: string; stage?: string; temperature?: string; demo?: boolean; sort?: string;
    limit?: number; offset?: number;
  }) => get<{ items: Lead[]; total: number }>(`/leads${query(params)}`),
  get: (id: string) => get<LeadDetail>(`/leads/${id}`),
  update: (
    id: string,
    body: { stage?: Stage; tags?: string[]; notes?: string; followup_state?: "active" | "paused" },
  ) => patch<LeadDetail>(`/leads/${id}`, body),
  markLost: (id: string, reason: string) => post<LeadDetail>(`/leads/${id}/mark-lost`, { reason }),
  timeline: (id: string) => get<TimelineItem[]>(`/leads/${id}/timeline`),
  policy: () => get<LeadPolicy>("/leads/policy"),
  setPolicy: (policy: LeadPolicy) => put<LeadPolicy>("/leads/policy", policy),
  importCsv: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<ImportResult>("/leads/import", { method: "POST", body: form });
  },
  exportUrl: (demo: boolean) => `/api/proxy/leads/export${query({ demo: demo || undefined })}`,
};
