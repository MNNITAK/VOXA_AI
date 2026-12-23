import { clerkMiddleware } from "@clerk/nextjs/server";
import { NextResponse } from "next/server";

import { authRequired } from "@/lib/server/access";

/**
 * Pages anyone may open. Everything else needs a session, including routes
 * added later. Pages listed here must not depend on the API: it refuses
 * requests without a session.
 */
const PUBLIC_PAGES = [
  /^\/(sign-in|sign-up|legal|api\/public)(\/|$)/,
  // Landing and sign-up steps of the funnel. The later steps build an agent.
  /^\/start(\/signup)?$/,
  // The Android app's welcome screen and its sign-in through Chrome.
  /^\/app(\/sign-in|\/ticket)?$/,
];

export default clerkMiddleware(
  async (auth, request) => {
    if (!authRequired) return;

    const { pathname } = request.nextUrl;

    if (pathname === "/") {
      // The home page is the signed-in dashboard; visitors get the landing page.
      const { userId } = await auth();
      return userId ? undefined : NextResponse.redirect(new URL("/start", request.url));
    }

    if (PUBLIC_PAGES.some((page) => page.test(pathname))) return;

    if (pathname.startsWith("/api/")) {
      // `auth.protect()` answers 404 or a redirect, which fetch() callers cannot
      // tell from a missing resource.
      const { userId } = await auth();
      return userId ? undefined : NextResponse.json({ detail: "Sign in to continue." }, { status: 401 });
    }

    await auth.protect();
  },
  { signInUrl: "/sign-in", signUpUrl: "/sign-up" },
);

export const config = {
  matcher: [
    // Everything but build assets and the icon. Not file extensions: `/agents/x.png`
    // is a page too.
    "/((?!_next/|favicon\\.ico$).*)",
    "/(api|trpc)(.*)",
    // Clerk's auto-proxy path. Without it the handshake never reaches
    // clerkMiddleware and sign-in fails in ways that look like a key problem.
    "/__clerk/:path*",
  ],
};
