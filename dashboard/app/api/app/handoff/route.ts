/**
 * One-time ticket that signs the Android app in as the user who is signed in
 * here, in Chrome. Google refuses sign-in inside an app's WebView, so the app
 * opens Chrome for it and takes the session back with this ticket.
 *
 * The ticket works once and for two minutes, and the page that asks for it sends
 * it only to the Voxa app package (`handOffUrl`).
 */

import { auth, clerkClient } from "@clerk/nextjs/server";
import { NextResponse } from "next/server";

const TICKET_SECONDS = 120;

export async function POST() {
  const { userId } = await auth();
  if (!userId) return NextResponse.json({ detail: "Sign in to continue." }, { status: 401 });
  const client = await clerkClient();
  const token = await client.signInTokens.createSignInToken({ userId, expiresInSeconds: TICKET_SECONDS });
  return NextResponse.json({ ticket: token.token }, { headers: { "Cache-Control": "no-store" } });
}
