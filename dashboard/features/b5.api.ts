/** Requests of the owner's home page, analytics and daily summary (`/api/v1/business`). */

import { get, post, put, query } from "@/lib/api";

export interface CallCounts {
  calls: number;
  inbound: number;
  outbound: number;
  /** Outgoing calls that rang, and those that a person answered. */
  rang: number;
  answered: number;
}

export interface HotLead {
  id: string;
  name: string | null;
  phone: string;
  score: number | null;
  last_interaction_at: string | null;
}

export interface Missed {
  reason: "callback" | "no_answer" | "waiting";
  /** Of the task for `callback`, of the lead otherwise. */
  id: string;
  name: string | null;
  phone: string | null;
  question: string | null;
  call_id: string | null;
  since: string | null;
}

export interface FollowUp {
  at: string;
  name: string | null;
  phone: string;
  lead_id: string | null;
}

export interface Booking {
  /** Null: booked in a conversation, without a time in the calendar. */
  at: string | null;
  name: string | null;
  phone: string | null;
  purpose: string | null;
  lead_id: string | null;
  call_id: string | null;
}

interface Listed<T> {
  total: number;
  items: T[];
}

export interface Home {
  /** False: no call and no lead yet. */
  started: boolean;
  /** Only self-demos exist, so these are shown. */
  demo: boolean;
  timezone: string;
  today: CallCounts;
  hot_leads: Listed<HotLead>;
  missed: Listed<Missed>;
  followups: Listed<FollowUp>;
  bookings: Listed<Booking>;
}

export interface Analytics {
  demo: boolean;
  timezone: string;
  first_day: string;
  last_day: string;
  totals: CallCounts;
  /** Null: nothing to divide by. */
  answer_rate: number | null;
  minutes: number;
  cost_usd: number;
  leads: number;
  converted: number;
  conversion: number | null;
  cost_per_lead_usd: number | null;
  days: Array<{ date: string; calls: number; answered: number }>;
  hours: Array<{ hour: number; calls: number; answered: number }>;
  languages: Array<{ language: string; calls: number }>;
}

export type DigestLanguage = "en" | "hi";

export interface Digest {
  enabled: boolean;
  language: DigestLanguage;
  at: string;
  timezone: string;
  telegram: boolean;
  email: boolean;
}

export const business = {
  home: () => get<Home>("/business/home"),
  analytics: (params: { days: number; demo: boolean }) =>
    get<Analytics>(`/business/analytics${query({ days: params.days, demo: params.demo || undefined })}`),
  callbackDone: (taskId: string) => post<void>(`/business/callbacks/${taskId}/done`),
  digest: () => get<Digest>("/business/digest"),
  setDigest: (body: { enabled: boolean; language: DigestLanguage }) => put<Digest>("/business/digest", body),
};
