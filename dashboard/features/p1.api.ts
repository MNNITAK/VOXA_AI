/** Requests of P1 (`/personal/*`), and how its pages write a time. */

import { del, get, patch, post, put, query } from "@/lib/api";

export interface Profile {
  display_name: string | null;
  timezone: string | null;
  language: string | null;
  require_pin_inbound: boolean;
  has_pin: boolean;
  personal_agent_id: string | null;
  telegram_linked: boolean;
}

export interface Phone {
  id: string;
  e164: string;
  label: string;
  is_primary: boolean;
  status: "unverified" | "verified" | "claiming" | "contested";
  verified_at: string | null;
  claim_until: string | null;
}

type Source = "call" | "dashboard" | "telegram" | "brief";

export interface Note {
  id: string;
  title: string | null;
  body: string;
  tags: string[];
  source: Source;
  created_at: string;
}

export interface Task {
  id: string;
  title: string;
  notes: string | null;
  status: "open" | "done" | "cancelled";
  priority: number;
  due_at: string | null;
  source: Source;
}

/** One of the two calls a day; `at` is `HH:MM:SS` in the profile's time zone. */
export interface DailyCall {
  enabled: boolean;
  at: string;
  skip_empty: boolean;
}

export type DailyCalls = Record<"morning" | "evening", DailyCall>;

interface List<T> {
  items: T[];
  total: number;
}

const P = "/personal";

export const personal = {
  profile: () => get<Profile>(`${P}/profile`),
  saveProfile: (body: Partial<Pick<Profile, "display_name" | "timezone" | "language" | "require_pin_inbound">>) =>
    put<Profile>(`${P}/profile`, body),
  setPin: (pin: string, current_pin?: string) => put<void>(`${P}/pin`, { pin, current_pin: current_pin || null }),
  resetPin: () => post<void>(`${P}/pin/reset`),

  dailyCalls: () => get<DailyCalls>(`${P}/daily-calls`),
  saveDailyCalls: (body: DailyCalls) => put<DailyCalls>(`${P}/daily-calls`, body),

  phones: {
    list: () => get<Phone[]>(`${P}/phones`),
    add: (phone: string, label: string) => post<Phone>(`${P}/phones`, { phone, label }),
    makePrimary: (id: string) => patch<Phone>(`${P}/phones/${id}`, { is_primary: true }),
    verify: (id: string) => post<{ call_id: string; expires_at: string }>(`${P}/phones/${id}/verify`),
    confirm: (id: string, code: string) => post<Phone>(`${P}/phones/${id}/confirm`, { code }),
    release: (id: string) => post<void>(`${P}/phones/${id}/release`),
    blockClaim: (id: string) => post<Phone>(`${P}/phones/${id}/block-claim`),
    remove: (id: string) => del(`${P}/phones/${id}`),
  },

  notes: {
    list: (q?: string) => get<List<Note>>(`${P}/notes${query({ q, limit: 100 })}`),
    add: (title: string, body: string) => post<Note>(`${P}/notes`, { title: title || null, body }),
    update: (id: string, title: string, body: string) =>
      patch<Note>(`${P}/notes/${id}`, { title: title || null, body }),
    remove: (id: string) => del(`${P}/notes/${id}`),
  },

  tasks: {
    list: (status: Task["status"], q?: string) => get<List<Task>>(`${P}/tasks${query({ status, q, limit: 100 })}`),
    add: (title: string, due_at: string | null) => post<Task>(`${P}/tasks`, { title, due_at }),
    setStatus: (id: string, status: Task["status"]) => patch<Task>(`${P}/tasks/${id}`, { status }),
    remove: (id: string) => del(`${P}/tasks/${id}`),
  },
};

/** `Fri, 19 Dec, 7:00 am` in the reader's language and the browser's zone. */
export function when(iso: string, locale: string): string {
  return new Date(iso).toLocaleString(locale === "hi" ? "hi-IN" : "en-IN", {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "numeric",
    minute: "2-digit",
  });
}

/** The value of a `datetime-local` input as an instant. */
export const toIso = (local: string): string | null => (local ? new Date(local).toISOString() : null);

/** `7:00 am`, as {@link when}. */
export const time = (iso: string, locale: string): string =>
  new Date(iso).toLocaleTimeString(locale === "hi" ? "hi-IN" : "en-IN", { hour: "numeric", minute: "2-digit" });

/** Whether it is on this day in the browser's zone. */
export const isToday = (iso: string | null): boolean =>
  iso !== null && new Date(iso).toDateString() === new Date().toDateString();
