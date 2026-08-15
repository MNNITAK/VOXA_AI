/**
 * Step 0 — Landing.
 *
 * Costs nothing to serve and asks for nothing, which is the point: everything
 * before the gate has to earn the signup on its own.
 *
 * A server component so it can carry its own <title> and load its own
 * typeface. The console runs on a system stack; the landing page is the one
 * surface a stranger judges on looks, so it gets Manrope — self-hosted by
 * next/font at build time rather than fetched from Google at runtime, which
 * keeps the page free of third-party requests.
 */

import type { Metadata } from "next";
import { Manrope } from "next/font/google";

import { Landing } from "@/components/funnel/Landing";

const manrope = Manrope({
  subsets: ["latin"],
  weight: ["400", "500", "600", "700", "800"],
  display: "swap",
});

export const metadata: Metadata = {
  title: "VOXA AI — Give your business an AI employee",
  description:
    "Create your own AI calling agent in minutes. Describe your business, listen to it talk, put it on a phone number. No developer required.",
};

export default function LandingPage() {
  return (
    <div className={manrope.className}>
      <Landing />
    </div>
  );
}
