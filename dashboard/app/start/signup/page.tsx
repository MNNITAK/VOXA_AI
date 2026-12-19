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
 * should continue to the dashboard, not be shown a sign-in form again.
 *
 * The workspace is created on the first API call, not here. A one-tap Google
 * sign-in carries no organisation, so `AUTO_PROVISION_WORKSPACE=true` gives
 * that person their own empty workspace the moment the backend first sees their
 * token — which is also why the proxy has to forward it.
 */

"use client";

import { SignUp, Show } from "@clerk/nextjs";
import { ArrowRight } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { ButtonLink } from "@/components/ui";

export default function SignupPage() {
  return (
    <FunnelPage
      step="signup"
      title="Create your account"
      lede="Sign in with Google. There is no card and nothing to fill in."
    >
      <Show when="signed-out">
        <div className="flex justify-center">
          <SignUp
            routing="hash"
            fallbackRedirectUrl="/"
            signInFallbackRedirectUrl="/"
          />
        </div>
      </Show>

      <Show when="signed-in">
        <div className="rounded-xl border border-[var(--border)] bg-[var(--surface-1)] p-8 text-center">
          <p className="text-sm text-[var(--text-muted)]">
            You are signed in. Your workspace is ready.
          </p>
          <ButtonLink href="/" className="mt-5">
            Open my dashboard
            <ArrowRight className="ml-1.5 h-4 w-4" />
          </ButtonLink>
        </div>
      </Show>

      <ul className="mt-8 space-y-2 text-sm text-[var(--text-muted)]">
        <li>· Your own private workspace, created automatically</li>
        <li>· Free during the beta</li>
        <li>· Phone calls work with +91 numbers only; browser calls work from anywhere</li>
      </ul>
    </FunnelPage>
  );
}
