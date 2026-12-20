/** Requests of the Connectors page. Shapes: `control_plane/api/connectors.py`. */

import { del, get, post, put, query } from "@/lib/api";

export type Tier = "read" | "draft" | "write" | "external_send" | "money";
export type Mode = "auto" | "confirm" | "never";
export type Decision =
  | "allowed"
  | "denied"
  | "confirm_requested"
  | "confirmed"
  | "executed"
  | "failed";

export interface Tool {
  name: string;
  description: string;
  tier: Tier;
  mode: Mode;
  /** Only on calls with the account's owner. */
  personal: boolean;
  /** With other people only if the agent is allowed to. */
  agent_opt_in: boolean;
}

export interface Account {
  id: string;
  label: string;
  status: "connected" | "pending" | "error";
  needs_reconnect: boolean;
  settings: Record<string, unknown>;
  last_ok_at: string | null;
  last_error_at: string | null;
  created_at: string;
  tools: Tool[];
}

/** The part of JSON Schema that `connect_schema` uses. */
export interface FieldSchema {
  type: "string" | "boolean" | "number" | "integer" | "array" | "object";
  description?: string;
  enum?: string[];
}

export interface Connector {
  id: string;
  name: string;
  description: string;
  auth_kind: "oauth" | "link_code" | "api_key" | "platform" | "none";
  group: string | null;
  configured: boolean;
  max_accounts: number;
  connect_schema: { properties?: Record<string, FieldSchema>; required?: string[] };
  tools: Tool[];
  accounts: Account[];
}

export interface Connected {
  account: Account;
  show_once: Record<string, string>;
}

export interface AuditEntry {
  id: number;
  occurred_at: string;
  call_id: string | null;
  connector_id: string;
  tool_name: string;
  decision: Decision;
  reason: string | null;
}

const path = (id: string) => `/connectors/${encodeURIComponent(id)}`;

export const connectors = {
  list: () => get<Connector[]>("/connectors"),
  connect: (id: string, fields: Record<string, unknown>) =>
    post<Connected>(`${path(id)}/connect`, { fields }),
  test: (id: string, accountId: string) =>
    post<{ ok: boolean; message: string }>(`${path(id)}/test`, { account_id: accountId }),
  disconnect: (id: string, accountId: string) =>
    del(`${path(id)}/accounts/${encodeURIComponent(accountId)}`),

  /** Leaves the dashboard for the provider's sign-in. `services`: with `google` only. */
  signIn: async (id: string, services: string[] = []) => {
    const params = new URLSearchParams({ redirect_to: "/connectors" });
    for (const service of services) params.append("service", service);
    const { authorization_url } = await get<{ authorization_url: string }>(
      `${path(id)}/oauth/start?${params}`,
    );
    if (!authorization_url.startsWith("https://")) throw new Error("Unexpected sign-in address.");
    window.location.assign(authorization_url);
  },

  setMode: (connectorId: string, toolName: string, mode: Mode) =>
    put<unknown>("/tool-policies", {
      policies: [{ connector_id: connectorId, tool_name: toolName, mode }],
    }),
  audit: (params: { before_id?: number; decision?: string; limit: number }) =>
    get<AuditEntry[]>(`/tool-audit${query(params)}`),
};
