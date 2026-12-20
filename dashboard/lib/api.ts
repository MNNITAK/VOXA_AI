/** Typed client for the control-plane API, via the server-side proxy. */

import type {
  Agent,
  AgentConfig,
  AgentTemplate,
  AnalyticsOverview,
  BreakerSnapshot,
  Call,
  CallDetail,
  Campaign,
  ChainTestResult,
  Contact,
  ContactDetail,
  CredentialStatus,
  EnumOption,
  Language,
  LiveCall,
  Me,
  Paginated,
  PhoneNumber,
  Pipeline,
  ProviderChain,
  ProviderInfo,
  SystemHealth,
  TimeseriesPoint,
  Usage,
  VadConfig,
  VadOverview,
  VadPoint,
  VadSegment,
  VadSeries,
  Voice,
  Why,
} from "./types";

const BASE = "/api/proxy";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly detail?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }

  /** The API's machine-readable reason, e.g. `signup_closed`. */
  get code(): string | null {
    const code = (this.detail as { code?: unknown } | null)?.code;
    return typeof code === "string" ? code : null;
  }
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers: {
      ...(init?.body && !(init.body instanceof FormData)
        ? { "Content-Type": "application/json" }
        : {}),
      // A new workspace takes its timezone from here.
      "X-Timezone": Intl.DateTimeFormat().resolvedOptions().timeZone ?? "",
      ...init?.headers,
    },
  });

  if (response.status === 204) return undefined as T;

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }

  if (!response.ok) {
    // FastAPI puts the human-readable message on `detail`; validation errors
    // arrive as an array of field errors, which we flatten for display.
    const detail = (payload as { detail?: unknown })?.detail;
    let message = `Request failed (${response.status})`;
    if (response.status === 501) {
      message = "This is not available.";
    } else if (response.status === 404 && typeof detail === "string" && /^\S+ \S+ not found$/.test(detail)) {
      // The API names the row it did not find, which tells the reader nothing.
      message = "This was not found. It may have been deleted.";
    } else if (typeof detail === "string") {
      message = detail;
    } else if (Array.isArray(detail)) {
      message = detail
        .map((e: { loc?: string[]; msg?: string }) =>
          `${(e.loc ?? []).slice(1).join(".") || "field"}: ${e.msg ?? "invalid"}`,
        )
        .join("; ");
    }
    throw new ApiError(message, response.status, payload);
  }

  return payload as T;
}

// Exported for `features/<id>.api.ts`, where a feature keeps its own calls.
export const get = <T>(path: string) => request<T>(path);
export const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });
export const put = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "PUT", body: JSON.stringify(body) });
export const patch = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "PATCH", body: JSON.stringify(body) });
export const del = (path: string) => request<void>(path, { method: "DELETE" });

export function query(params: Record<string, string | number | boolean | undefined | null>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  }
  const str = search.toString();
  return str ? `?${str}` : "";
}

export const api = {
  /** Who is signed in. `/admin` routes answer 403 unless `is_platform_admin`. */
  me: () => get<Me>("/me"),
  connectors: {
    /** `code` is null when the user declined at the provider. */
    completeOAuth: (state: string, code: string | null) =>
      post<{ connector_id: string; redirect_to: string; connected: string[]; declined: string[] }>(
        "/connectors/oauth/complete",
        { state, code },
      ),
  },

  /** 501 until F3 ships it. */
  usage: { get: () => get<Usage>("/usage") },

  meta: {
    enums: () => get<Record<string, EnumOption[]>>("/meta/enums"),
    languages: () => get<Language[]>("/meta/languages"),
    defaults: () => get<AgentConfig>("/meta/defaults"),
    tools: () => get<Array<Record<string, unknown>>>("/meta/tools"),
    health: () => get<SystemHealth>("/meta/health"),
    templates: () => get<AgentTemplate[]>("/meta/templates"),
    /** Wizard answers → a complete, already-validated agent config. */
    buildTemplate: (templateId: string, answers: Record<string, string>) =>
      post<AgentConfig>(`/meta/templates/${templateId}/build`, answers),
  },

  agents: {
    list: () => get<Agent[]>("/agents"),
    get: (id: string) => get<Agent>(`/agents/${id}`),
    create: (name: string, description: string, config: AgentConfig) =>
      post<Agent>("/agents", { name, description, config }),
    update: (id: string, body: Partial<{ name: string; description: string; config: AgentConfig; is_active: boolean }>) =>
      patch<Agent>(`/agents/${id}`, body),
    remove: (id: string) => del(`/agents/${id}`),
    duplicate: (id: string) => post<Agent>(`/agents/${id}/duplicate`),
    previewPrompt: (config: AgentConfig) =>
      post<{
        prompt: string;
        characters: number;
        estimated_tokens: number;
        first_message: string;
        effective_max_tokens: number;
        unresolved_variables: string[];
      }>("/agents/preview-prompt", config),
  },

  credentials: {
    list: () => get<CredentialStatus[]>("/admin/credentials"),
    save: (provider: string, secret: string, label = "", settings: Record<string, unknown> = {}) =>
      put<CredentialStatus>("/admin/credentials", { provider, secret, label, settings }),
    saveOptions: (provider: string, settings: Record<string, unknown>) =>
      put<CredentialStatus>(`/admin/credentials/${provider}/options`, { settings }),
    verify: (provider: string) =>
      post<{ provider: string; ok: boolean; error: string | null }>(`/admin/credentials/${provider}/verify`),
    remove: (provider: string) => del(`/admin/credentials/${provider}`),
  },

  providers: {
    list: (modality?: string) => get<ProviderInfo[]>(`/providers${query({ modality })}`),
    health: () =>
      get<{ breakers: BreakerSnapshot[]; unhealthy: string[]; degraded: string[] }>("/admin/providers/health"),
    resetBreakers: (key?: string) => post(`/admin/providers/health/reset${query({ key })}`),
    voices: (provider: string, language?: string) =>
      get<Voice[]>(`/providers/voices${query({ provider, language })}`),
    testChain: (modality: string, chain: ProviderChain, sample?: string, language?: string) =>
      post<ChainTestResult>("/admin/providers/test-chain", { modality, chain, sample, language }),
    recommended: (language: string) =>
      get<{
        language: string;
        name: string;
        native_name: string;
        rtl: boolean;
        stt: Array<{ provider: string; role: string }>;
        tts: Array<{ provider: string; role: string }>;
      }>(`/providers/recommended${query({ language })}`),
  },

  calls: {
    list: (params: { agent_id?: string; status?: string; search?: string; limit?: number; offset?: number } = {}) =>
      get<Paginated<Call>>(`/calls${query(params)}`),
    get: (id: string) => get<CallDetail>(`/calls/${id}`),
    create: (body: {
      agent_id: string;
      phone_number: string;
      variables?: Record<string, unknown>;
      metadata?: Record<string, unknown>;
      overrides?: Record<string, unknown>;
      scheduled_at?: string | null;
    }) => post<Call & { why: Why | null }>("/calls", body),
    /**
     * Browser call, step 1: reserve a room and get join credentials.
     *
     * The agent is deliberately not in the room yet. It greets the moment it
     * connects, so dispatching before the browser has finished negotiating
     * WebRTC throws the greeting away — call `connectWeb` once joined.
     */
    startWeb: (body: {
      agent_id: string;
      variables?: Record<string, unknown>;
      metadata?: Record<string, unknown>;
    }) =>
      post<{ call_id: string; room_name: string; token: string; livekit_url: string }>(
        "/calls/web",
        body,
      ),
    /** Browser call, step 2: bring the agent in, now that we are listening. */
    connectWeb: (callId: string) => post<Call>(`/calls/web/${callId}/connect`),
    batch: (body: {
      agent_id: string;
      contacts: Array<Record<string, unknown>>;
      concurrency?: number;
      overrides?: Record<string, unknown>;
    }) =>
      post<{ requested: number; dispatched: number; failed: number; results: Array<Record<string, unknown>> }>(
        "/calls/batch",
        body,
      ),
    uploadCsv: async (file: File) => {
      const form = new FormData();
      form.append("file", file);
      return request<{
        filename: string;
        detected_phone_column: string;
        variable_columns: string[];
        contacts: Array<{ phone_number: string; variables: Record<string, string> }>;
        accepted: number;
        rejected: Array<{ row: number; reason: string }>;
      }>("/calls/upload-csv", { method: "POST", body: form });
    },
    retry: (id: string) => post<Call>(`/calls/${id}/retry`),
    retryAllFailed: (agentId?: string) =>
      post<{ eligible: number; retried: number }>(`/calls/retry-failed${query({ agent_id: agentId })}`),
    hangup: (id: string) => post<{ call_id: string; status: string }>(`/calls/${id}/hangup`),
  },

  contacts: {
    list: (params: { search?: string; stage?: string; needs_follow_up?: boolean; limit?: number; offset?: number } = {}) =>
      get<Paginated<Contact>>(`/contacts${query(params)}`),
    get: (id: string) => get<ContactDetail>(`/contacts/${id}`),
    pipeline: () => get<Pipeline>("/contacts/pipeline"),
    update: (id: string, body: Partial<Contact>) => patch<Contact>(`/contacts/${id}`, body),
    remove: (id: string) => del(`/contacts/${id}`),
  },

  numbers: {
    list: () => get<PhoneNumber[]>("/numbers"),
    add: (body: { e164: string; label?: string; agent_id?: string | null }) =>
      post<PhoneNumber>("/admin/numbers", body),
    update: (id: string, body: Partial<PhoneNumber>) => patch<PhoneNumber>(`/numbers/${id}`, body),
    remove: (id: string) => del(`/admin/numbers/${id}`),
    inboundStatus: () =>
      get<{ configured: boolean; trunks: Array<{ id: string; name: string; numbers: string[] }>; rules: Array<{ id: string; name: string }>; problem?: string }>(
        "/admin/numbers/telephony/inbound-status",
      ),
  },

  /** VAD debugger. Reads are resolution-aware: pass the window you are
   *  looking at and the number of points you can draw, and the server decides
   *  between buckets and raw 20ms frames. */
  vad: {
    overview: (callId: string) => get<VadOverview>(`/calls/${callId}/vad`),
    series: (callId: string, params: { from_ms?: number; to_ms?: number; max_points?: number } = {}) =>
      get<VadSeries>(`/calls/${callId}/vad/series${query(params)}`),
    /** Un-aggregated frames for a narrow window - the inspector's payload. */
    frames: (callId: string, from_ms: number, to_ms: number) =>
      get<{ frames: VadPoint[]; config: VadConfig }>(
        `/calls/${callId}/vad/frames${query({ from_ms, to_ms })}`,
      ),
    segments: (callId: string) =>
      get<{ segments: VadSegment[] }>(`/calls/${callId}/vad/segments`),
  },

  templates: {
    list: () => get<AgentTemplate[]>("/meta/templates"),
    build: (id: string, answers: Record<string, string>) =>
      post<AgentConfig>(`/meta/templates/${id}/build`, answers),
  },

  campaigns: {
    list: () => get<Campaign[]>("/campaigns"),
    get: (id: string) => get<Campaign & Record<string, unknown>>(`/campaigns/${id}`),
    create: (body: Record<string, unknown>) => post<Campaign>("/campaigns", body),
    contacts: (id: string, params: { status?: string; limit?: number } = {}) =>
      get<{ items: Array<Record<string, unknown>> }>(`/campaigns/${id}/contacts${query(params)}`),
    start: (id: string, batchSize?: number) =>
      post<{ status: string; dispatched: number }>(`/campaigns/${id}/start${query({ batch_size: batchSize })}`),
    pause: (id: string) => post<{ status: string }>(`/campaigns/${id}/pause`),
    resume: (id: string) => post<{ status: string }>(`/campaigns/${id}/resume`),
    remove: (id: string) => del(`/campaigns/${id}`),
  },

  analytics: {
    overview: (days = 7) => get<AnalyticsOverview>(`/analytics/overview${query({ days })}`),
    timeseries: (days = 14) => get<TimeseriesPoint[]>(`/analytics/timeseries${query({ days })}`),
    breakdown: (days = 30) =>
      get<{
        outcomes: Array<{ outcome: string; count: number }>;
        sentiment: Array<{ sentiment: string; count: number }>;
        languages: Array<{ language: string; count: number; avg_duration_s: number }>;
        agents: Array<{
          agent_id: string;
          agent_name: string;
          calls: number;
          cost: number;
          avg_duration_s: number;
          avg_latency_ms: number;
          success_rate: number;
        }>;
        providers: {
          usage: Record<string, Array<{ provider: string; calls: number }>>;
          spend: Record<string, number>;
        };
      }>(`/analytics/breakdown${query({ days })}`),
    latency: (days = 7) =>
      get<{ samples: number; stages: Record<string, { avg: number; p50: number; p95: number }> }>(
        `/analytics/latency${query({ days })}`,
      ),
    failures: (limit = 20) =>
      get<Array<{ call_id: string; phone_number: string; agent_id: string; error: string; created_at: string; attempt: number }>>(
        `/analytics/failures${query({ limit })}`,
      ),
  },

  monitor: {
    active: () => get<{ calls: LiveCall[]; count: number }>("/monitor/active"),
    call: (id: string) => get<LiveCall>(`/monitor/active/${id}`),
    /** Single-use credential for the live stream. See `lib/monitor.ts`. */
    ticket: () => post<{ ticket: string; expires_in: number }>("/monitor/tickets"),
  },
};
