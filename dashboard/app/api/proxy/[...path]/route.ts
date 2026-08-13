/**
 * Server-side proxy to the FastAPI control plane.
 *
 * Everything the browser calls goes through here so the API key stays on the
 * server and never reaches the bundle. It also means the dashboard has no CORS
 * requirements and can be deployed on a different host from the API.
 */

import { auth } from "@clerk/nextjs/server";
import { NextRequest, NextResponse } from "next/server";

const API_URL = (process.env.CONTROL_PLANE_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const API_KEY = process.env.CONTROL_PLANE_API_KEY ?? "";

/** Hop-by-hop headers that must not be forwarded. */
const STRIPPED = new Set([
  "host",
  "connection",
  "keep-alive",
  "transfer-encoding",
  "upgrade",
  "content-length",
]);

async function forward(request: NextRequest, path: string[]): Promise<NextResponse> {
  const target = `${API_URL}/api/v1/${path.join("/")}${request.nextUrl.search}`;

  const headers = new Headers();
  request.headers.forEach((value, key) => {
    if (!STRIPPED.has(key.toLowerCase())) headers.set(key, value);
  });
  if (API_KEY) headers.set("X-API-Key", API_KEY);

  // Attach the signed-in customer's identity.
  //
  // This is what makes tenancy real. The control plane resolves scope in order
  // of specificity — identity first, then a workspace key, then the global
  // operator key — so without this header every request arrives as the
  // operator and lands in the default workspace, no matter who is signed in.
  //
  // Minted server-side and never exposed to the bundle, same as the API key
  // above. A signed-out visitor simply has no token, which is not an error:
  // the public funnel pages are meant to work before anyone signs in.
  try {
    const { getToken } = await auth();
    const jwt = await getToken();
    if (jwt) headers.set("Authorization", `Bearer ${jwt}`);
  } catch {
    // Clerk not configured, or no session. Fall through to key auth.
  }

  const init: RequestInit = { method: request.method, headers, cache: "no-store" };

  if (!["GET", "HEAD"].includes(request.method)) {
    // Pass the body through untouched so multipart uploads (CSV import) keep
    // their boundary intact.
    init.body = await request.arrayBuffer();
    // @ts-expect-error -- required by undici when a body is present
    init.duplex = "half";
  }

  let response: Response;
  try {
    response = await fetch(target, init);
  } catch (error) {
    // The control plane being down is the single most likely setup problem, so
    // say so explicitly rather than surfacing a bare network error.
    return NextResponse.json(
      {
        detail:
          `Cannot reach the control plane at ${API_URL}. ` +
          `Start it with: uvicorn control_plane.main:app --reload`,
        cause: error instanceof Error ? error.message : String(error),
      },
      { status: 503 },
    );
  }

  if (response.status === 204) {
    return new NextResponse(null, { status: 204 });
  }

  const body = await response.arrayBuffer();
  return new NextResponse(body, {
    status: response.status,
    headers: {
      "content-type": response.headers.get("content-type") ?? "application/json",
    },
  });
}

type Ctx = { params: Promise<{ path: string[] }> };

export async function GET(request: NextRequest, ctx: Ctx) {
  return forward(request, (await ctx.params).path);
}
export async function POST(request: NextRequest, ctx: Ctx) {
  return forward(request, (await ctx.params).path);
}
export async function PUT(request: NextRequest, ctx: Ctx) {
  return forward(request, (await ctx.params).path);
}
export async function PATCH(request: NextRequest, ctx: Ctx) {
  return forward(request, (await ctx.params).path);
}
export async function DELETE(request: NextRequest, ctx: Ctx) {
  return forward(request, (await ctx.params).path);
}
