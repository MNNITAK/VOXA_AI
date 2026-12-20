/** Opens the live-monitor WebSocket. */

import { api } from "./api";

/**
 * Where the browser reaches the control plane directly: WebSockets cannot go
 * through the Next.js proxy. Behind Caddy that is this origin, which routes
 * `/api/v1` to the control plane. Without it (port 3000) it is port 8000 of the
 * same host. `NEXT_PUBLIC_API_WS_URL` overrides both, e.g. `wss://api.example.com`.
 */
function socketBase(): string {
  const configured = process.env.NEXT_PUBLIC_API_WS_URL;
  if (configured) return configured.replace(/\/$/, "");

  const { protocol, hostname, host, port } = window.location;
  const scheme = protocol === "https:" ? "wss" : "ws";
  return `${scheme}://${port === "3000" ? `${hostname}:8000` : host}`;
}

/**
 * A handshake cannot carry headers, so the signed-in session is exchanged for a
 * ticket that works once, within a minute. Call this again for every reconnect.
 */
export async function openMonitorSocket(): Promise<WebSocket> {
  const { ticket } = await api.monitor.ticket();
  return new WebSocket(`${socketBase()}/api/v1/monitor/stream?ticket=${encodeURIComponent(ticket)}`);
}
