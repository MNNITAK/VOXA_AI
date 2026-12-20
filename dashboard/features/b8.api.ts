/** Who answers the shared number: the user's own calls, and the admin's open agent. */

import { del, get, put } from "@/lib/api";

export interface Inbound {
  /** One of the user's business agents; null is their assistant. */
  agent_id: string | null;
  unavailable: boolean;
  number: string | null;
  phone_verified: boolean;
  has_pin: boolean;
}

export interface OpenLimits {
  calls_per_caller: number;
  calls_per_day: number;
  minutes_per_day: number;
  usd_per_day: number;
}

export interface OpenLine {
  agent_id: string | null;
  until: string | null;
  limits: OpenLimits | null;
  today: { calls: number; minutes: number; usd: number };
  number: string | null;
}

const LINE = "/admin/open-line";

export const inbound = {
  get: () => get<Inbound>("/personal/inbound"),
  choose: (agent_id: string | null) => put<Inbound>("/personal/inbound", { agent_id }),
  line: () => get<OpenLine>(LINE),
  open: (body: OpenLimits & { agent_id: string; hours: number }) => put<OpenLine>(LINE, body),
  close: () => del(LINE),
};
