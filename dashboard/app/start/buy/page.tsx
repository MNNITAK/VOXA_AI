/**
 * Step 6 — Buy. The paywall.
 *
 * ---------------------------------------------------------------------------
 * PAYMENT GATEWAY SLOT
 * ---------------------------------------------------------------------------
 * `<PaymentSlot/>` below is where the provider's widget mounts (Razorpay
 * Checkout, Stripe Elements, whatever you land on). It is a marked empty space
 * on purpose — a fake card form is the one placeholder that can actually harm
 * you, because a prospect may type a real card number into it.
 *
 * Wiring it up needs three things that do not exist yet, all Milestone B:
 *
 *   - a credit ledger (no table today; grep for `credit` returns nothing)
 *   - number inventory and assignment (`/numbers` is manual CRUD — an operator
 *     records a number they already own; there is no purchase or allocation)
 *   - a webhook that credits the ledger only on the provider's callback, never
 *     on the browser returning to a success URL, which is trivially forged
 *
 * Until then this screen collects intent and nothing else.
 */

"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { ArrowRight, Check } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { Button, Spinner, cx } from "@/components/ui";

const PLANS = [
  {
    id: "starter",
    name: "Starter",
    price: "₹2,400",
    cadence: "/month",
    blurb: "One number, 500 minutes.",
    features: ["1 phone number", "500 minutes included", "₹4.5/min thereafter", "Email support"],
  },
  {
    id: "growth",
    name: "Growth",
    price: "₹7,900",
    cadence: "/month",
    blurb: "Three numbers, 2,000 minutes, full site indexing.",
    features: [
      "3 phone numbers",
      "2,000 minutes included",
      "₹3.9/min thereafter",
      "Full website index",
      "Campaigns and CSV import",
    ],
    featured: true,
  },
];

/** The provider's widget mounts here. Intentionally inert — see file header. */
function PaymentSlot() {
  return (
    <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-8 text-center">
      <p className="text-xs uppercase tracking-widest text-[var(--text-dim)]">
        Payment gateway
      </p>
      <p className="mx-auto mt-3 max-w-sm text-sm leading-relaxed text-[var(--text-muted)]">
        Checkout mounts here. Left empty deliberately — a placeholder card form
        risks someone typing a real card number into something that goes
        nowhere.
      </p>
    </div>
  );
}

function BuyInner() {
  const agentId = useSearchParams().get("agent");
  const [selected, setSelected] = useState("growth");

  return (
    <FunnelPage
      step="buy"
      wide
      title="Give it a number of its own"
      lede="Your agent is built and you have heard it work. This is the first point at which anything costs money."
    >
      <div className="grid gap-4 sm:grid-cols-2">
        {PLANS.map((plan) => (
          <button
            key={plan.id}
            type="button"
            onClick={() => setSelected(plan.id)}
            className={cx(
              "rounded-xl border p-6 text-left transition-colors",
              selected === plan.id
                ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                : "border-[var(--border)] bg-[var(--surface-1)] hover:border-[var(--border-strong)]",
            )}
          >
            <div className="flex items-baseline justify-between">
              <h2 className="text-sm font-medium text-[var(--text)]">{plan.name}</h2>
              {plan.featured && (
                <span className="rounded-full bg-[var(--accent)]/15 px-2 py-0.5 text-[10px] uppercase tracking-widest text-[var(--accent)]">
                  Popular
                </span>
              )}
            </div>
            <p className="mt-3">
              <span className="text-2xl font-semibold text-[var(--text)]">{plan.price}</span>
              <span className="text-sm text-[var(--text-dim)]">{plan.cadence}</span>
            </p>
            <p className="mt-1 text-sm text-[var(--text-muted)]">{plan.blurb}</p>
            <ul className="mt-4 space-y-1.5">
              {plan.features.map((f) => (
                <li key={f} className="flex items-start gap-2 text-sm text-[var(--text-muted)]">
                  <Check className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--ok)]" />
                  {f}
                </li>
              ))}
            </ul>
          </button>
        ))}
      </div>

      <div className="mt-8">
        <PaymentSlot />
      </div>

      <div className="mt-10 flex justify-end">
        <Link href={agentId ? `/start/index?agent=${agentId}` : "/start/index"}>
          <Button>
            Continue
            <ArrowRight className="ml-1.5 h-4 w-4" />
          </Button>
        </Link>
      </div>
    </FunnelPage>
  );
}

export default function BuyPage() {
  return (
    <Suspense fallback={<Spinner className="mx-auto mt-32" />}>
      <BuyInner />
    </Suspense>
  );
}
