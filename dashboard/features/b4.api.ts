/** Calls to a lead, planned by the owner (`/api/v1/leads/{id}`). */

import { post } from "@/lib/api";

export interface PlannedCall {
  id: string;
  status: string;
  failure_reason: string | null;
  run_at: string | null;
}

export const leadCalls = {
  now: (id: string, note: string) => post<PlannedCall>(`/leads/${id}/call-now`, { note }),
  schedule: (id: string, at: Date, note: string) =>
    post<PlannedCall>(`/leads/${id}/schedule`, { at: at.toISOString(), note }),
};
