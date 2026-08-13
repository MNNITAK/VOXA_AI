/**
 * Step 1 — Sign up. The gate.
 *
 * One tap, no form, no card: everything before this point was free to consume,
 * and the only thing being asked for here is an identity to hang a workspace
 * on.
 *
 * Authentication is Clerk. The only thing this step does beyond rendering the
 * widget is decide where a signed-in person goes next, which is why it is a
 * page rather than a redirect: someone who is already signed in and lands here
 * should continue into the funnel, not be shown a sign-in form again.
 *
 * The workspace is created on the first API call, not here. A one-tap Google
 * sign-in carries no organisation, so `AUTO_PROVISION_WORKSPACE=true` gives
 * that person their own empty workspace the moment the backend first sees their
 * token — which is also why the proxy has to forward it.
 */

"use client";

import { SignUp, Show } from "@clerk/nextjs";
import Link from "next/link";
import { ArrowRight } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { Button } from "@/components/ui";

export default function SignupPage() {
  return (
    <FunnelPage
      step="signup"
      title="Create your account"
      lede="We only need somewhere to keep your agent — no card, and nothing to fill in."
    >
      <Show when="signed-out">
        <div className="flex justify-center">
          <SignUp
            routing="hash"
            fallbackRedirectUrl="/start/build"
            signInFallbackRedirectUrl="/start/build"
          />
        </div>
      </Show>

      <Show when="signed-in">
        <div className="rounded-xl border border-[var(--border)] bg-[var(--surface-1)] p-8 text-center">
          <p className="text-sm text-[var(--text-muted)]">
            You are signed in. Your workspace is ready.
          </p>
          <Link href="/start/build" className="mt-5 inline-block">
            <Button>
              Build my agent
              <ArrowRight className="ml-1.5 h-4 w-4" />
            </Button>
          </Link>
        </div>
      </Show>

      <ul className="mt-8 space-y-2 text-sm text-[var(--text-muted)]">
        <li>· Your own private workspace, created automatically</li>
        <li>· Ten minutes of real phone calls, free</li>
        <li>· Nothing charged until you choose a number</li>
      </ul>
    </FunnelPage>
  );
}
