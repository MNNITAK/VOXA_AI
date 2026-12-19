/** Requests of the Knowledge page. */

import { ApiError, del, get, post, put } from "@/lib/api";

export interface Source {
  id: string;
  agent_id: string | null;
  kind: "file" | "url" | "faq";
  title: string;
  url: string | null;
  size_bytes: number;
  status: "pending" | "processing" | "ready" | "failed";
  error: string | null;
  chunk_count: number;
  ingested_at: string | null;
  created_at: string;
}

export interface SearchAnswer {
  /** False: the agent would offer a call back instead of answering. */
  grounded: boolean;
  passages: Array<{
    source_id: string;
    source_title: string;
    heading: string | null;
    text: string;
    score: number;
  }>;
}

export interface FactSheet {
  agent_id: string;
  draft: string;
  approved: string | null;
  status: "draft" | "approved";
  version: number;
  approved_at: string | null;
}

export interface Faq {
  question: string;
  answer: string;
}

export const knowledge = {
  list: () => get<Source[]>("/knowledge/sources"),
  addUrl: (url: string, agent_id: string | null) =>
    post<Source>("/knowledge/sources/url", { url, agent_id }),
  addFaq: (title: string, items: Faq[], agent_id: string | null) =>
    post<Source>("/knowledge/sources/faq", { title, items, agent_id }),
  /** `lib/api.ts` sends JSON only. */
  upload: async (file: File, agent_id: string | null): Promise<Source> => {
    const body = new FormData();
    body.append("file", file);
    if (agent_id) body.append("agent_id", agent_id);
    const response = await fetch("/api/proxy/knowledge/sources/file", { method: "POST", body });
    const answer = await response.json().catch(() => null);
    if (!response.ok) {
      const detail = answer?.detail;
      throw new ApiError(
        typeof detail === "string" ? detail : `Request failed (${response.status})`,
        response.status,
        answer,
      );
    }
    return answer as Source;
  },
  addSample: () => post<Source>("/knowledge/sources/sample", {}),
  refresh: (id: string) => post<Source>(`/knowledge/sources/${id}/refresh`),
  remove: (id: string) => del(`/knowledge/sources/${id}`),
  ask: (query: string, agent_id: string | null) =>
    post<SearchAnswer>("/knowledge/search", { query, agent_id, limit: 3 }),
  factSheet: (agentId: string) => get<FactSheet>(`/knowledge/fact-sheets/${agentId}`),
  saveFactSheet: (agentId: string, draft: string, approve: boolean) =>
    put<FactSheet>(`/knowledge/fact-sheets/${agentId}`, { draft, approve }),
  draftFactSheet: (agentId: string) => post<FactSheet>(`/knowledge/fact-sheets/${agentId}/draft`),
};
