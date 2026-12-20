/**
 * Server-side proxy to the FastAPI control plane.
 *
 * Adds exactly two things the browser cannot be trusted to send: the signed-in
 * user's Clerk JWT, and their IP address vouched for by `PROXY_SECRET`. It holds
 * no key of its own, so a request without a session gets nothing.
 */

import { auth } from "@clerk/nextjs/server";
import { NextRequest, NextResponse } from "next/server";

import { authRequired } from "@/lib/server/access";

const API_URL = (process.env.CONTROL_PLANE_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const PROXY_SECRET = process.env.PROXY_SECRET ?? "";

const PREFIX = "/api/proxy/";

/**
 * The only request headers passed on. An allowlist, so that a browser cannot
 * send credentials or client-IP headers of its own, and its cookies stay here.
 */
const FORWARDED = ["accept", "accept-language", "content-type", "idempotency-key", "x-timezone"];

/** The only response headers passed back. */
const RETURNED = ["content-type", "content-disposition", "cache-control", "retry-after"];

/**
 * The one cookie of the API's own: it ties an OAuth connection to the browser
 * that started it. No other cookie passes in either direction.
 */
const OAUTH_COOKIE = "voxa_oauth_nonce";
const OAUTH_PATH = /^\/api\/v1\/connectors\/(oauth\/complete|[^/]+\/oauth\/start)$/;

const fail = (status: number, detail: string) => NextResponse.json({ detail }, { status });

/**
 * The address the reverse proxy saw. The last entry is the one it added (Caddy
 * overwrites the header); earlier entries could come from the client.
 */
function clientIp(request: NextRequest): string {
  return request.headers.get("x-forwarded-for")?.split(",").pop()?.trim() ?? "";
}

async function forward(request: NextRequest): Promise<NextResponse> {
  // The raw path, not the decoded params: re-joining those could turn an
  // encoded slash or dot segment into a different route.
  const base = new URL(`${API_URL}/api/v1/`);
  const target = new URL(base.href + request.nextUrl.pathname.slice(PREFIX.length));
  target.search = request.nextUrl.search;
  if (target.origin !== base.origin || !target.pathname.startsWith(base.pathname)) {
    return fail(404, "Not found.");
  }

  const headers = new Headers();
  for (const name of FORWARDED) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }

  const oauth = OAUTH_PATH.test(target.pathname);
  const nonce = oauth ? request.cookies.get(OAUTH_COOKIE)?.value : undefined;
  if (nonce && /^[\w-]+$/.test(nonce)) headers.set("Cookie", `${OAUTH_COOKIE}=${nonce}`);

  if (authRequired) {
    const { userId, getToken } = await auth();
    const jwt = userId ? await getToken() : null;
    if (!jwt) return fail(401, "Sign in to continue.");
    headers.set("Authorization", `Bearer ${jwt}`);

    // Without it every user shares this server's IP, and so one rate limit.
    if (!PROXY_SECRET) return fail(500, "PROXY_SECRET is not set on the dashboard.");
  }
  if (PROXY_SECRET) {
    headers.set("X-Proxy-Auth", PROXY_SECRET);
    headers.set("X-Client-IP", clientIp(request));
  }

  const init: RequestInit = { method: request.method, headers, cache: "no-store", redirect: "manual" };
  if (!["GET", "HEAD"].includes(request.method)) {
    // Pass the body through untouched so multipart uploads (CSV import) keep
    // their boundary intact.
    init.body = await request.arrayBuffer();
  }

  let response: Response;
  try {
    response = await fetch(target, init);
  } catch (error) {
    // The control plane being down is the single most likely setup problem, so
    // say so explicitly rather than surfacing a bare network error.
    console.error(`control plane unreachable at ${API_URL}`, error);
    return fail(
      503,
      authRequired
        ? "The service is unavailable. Try again in a minute."
        : `Cannot reach the control plane at ${API_URL}. ` +
            "Start it with: uvicorn control_plane.main:app --reload",
    );
  }

  const returned = new Headers();
  for (const name of RETURNED) {
    const value = response.headers.get(name);
    if (value) returned.set(name, value);
  }
  if (oauth) {
    for (const cookie of response.headers.getSetCookie()) {
      if (cookie.startsWith(`${OAUTH_COOKIE}=`)) returned.append("set-cookie", cookie);
    }
  }
  const empty = response.status === 204 || response.status === 304;
  return new NextResponse(empty ? null : await response.arrayBuffer(), {
    status: response.status,
    headers: returned,
  });
}

export {
  forward as GET,
  forward as POST,
  forward as PUT,
  forward as PATCH,
  forward as DELETE,
};
