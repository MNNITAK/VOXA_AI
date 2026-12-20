/** B2: requests of the agent builder. */

import { useRef, useState } from "react";

import { api, get, post, query } from "@/lib/api";
import type { Agent, AgentConfig } from "@/lib/types";

export type Industry = "education" | "clinic" | "real_estate" | "retail" | "services" | "other";
export type Purpose =
  | "receptionist"
  | "lead_qualification"
  | "appointments"
  | "support"
  | "collections"
  | "reminders";

export interface BuilderTemplate {
  id: Industry;
  industry: Industry;
  name: string;
  description: string;
  /** The first one is assumed when nothing is chosen. */
  purposes: Purpose[];
  capture_fields: string[];
}

export interface WizardAnswers {
  template_id?: string;
  industry?: Industry;
  purpose?: Purpose;
  business_name: string;
  about: string;
  escalate_when: string[];
  working_hours: string;
  languages: string[];
  owner_language: "en" | "hi";
}

export interface Draft {
  config: AgentConfig;
  notes: string[];
  drafts_left_today: number;
  /** Why this is the standard script; null when the AI wrote it. */
  fallback: "platform_limit" | "your_limit" | "unavailable" | null;
}

export interface QualityCheck {
  id: string;
  agent_id: string;
  agent_version: number;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  total: number;
  passed: number;
  failed: number;
  cost_usd: number;
  error: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface CheckSummary {
  check: string;
  passed: number;
  failed: number;
  details: string[];
  fixes: string[];
}

export interface SimulatedCall {
  id: string;
  seq: number;
  persona: string;
  verdict: "passed" | "failed" | "error";
  failures: Array<{ check: string; detail?: string; fix?: string }>;
  went_well: string[];
  transcript: Array<{ role: string; text: string }>;
}

export interface QualityCheckDetail extends QualityCheck {
  results: SimulatedCall[];
  went_well: CheckSummary[];
  to_fix: CheckSummary[];
}

export const builder = {
  templates: () => get<BuilderTemplate[]>("/builder/templates"),
  draft: (answers: WizardAnswers) => post<Draft>("/builder/draft", answers),
  checks: (agentId: string) => get<QualityCheck[]>(`/builder/quality-checks${query({ agent_id: agentId })}`),
  check: (id: string) => get<QualityCheckDetail>(`/builder/quality-checks/${id}`),
  startCheck: (agentId: string, calls: number, ownerLanguage: "en" | "hi") =>
    post<QualityCheck>("/builder/quality-checks", {
      agent_id: agentId,
      calls,
      owner_language: ownerLanguage,
    }),
  cancelCheck: (id: string) => post<QualityCheck>(`/builder/quality-checks/${id}/cancel`),
};

/**
 * Saves a draft as one agent, however often it is tried: a save whose answer got
 * lost is found again by its key, and then gets what was edited since.
 */
export function useSaveDraft(active: boolean): (config: AgentConfig) => Promise<Agent> {
  const [key] = useState(() => `${Date.now()}-${Math.random().toString(36).slice(2)}`);
  const tried = useRef(false);
  return async (config) => {
    const again = tried.current;
    tried.current = true;
    const agent = await post<Agent>("/agents", {
      name: config.name,
      config,
      is_active: active,
      request_key: key,
    });
    return again ? api.agents.update(agent.id, { name: config.name, config }) : agent;
  };
}
