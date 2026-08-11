/**
 * Returns the live-monitor WebSocket URL, with the API key attached server-side.
 *
 * WebSocket handshakes cannot carry custom headers from the browser, so the key
 * has to travel as a query parameter. Minting the URL here keeps it out of the
 * JavaScript bundle - the browser receives it only after the page has loaded.
 */

import { NextResponse } from "next/server";

const API_URL = (process.env.CONTROL_PLANE_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const API_KEY = process.env.CONTROL_PLANE_API_KEY ?? "";

export async function GET() {
  const scheme = API_URL.startsWith("https") ? "wss" : "ws";
  const host = API_URL.replace(/^https?:\/\//, "");
  const query = API_KEY ? `?api_key=${encodeURIComponent(API_KEY)}` : "";

  return NextResponse.json({ url: `${scheme}://${host}/api/v1/monitor/stream${query}` });
}
