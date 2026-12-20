/**
 * Step 0 — Landing.
 *
 * Costs nothing to serve and asks for nothing, which is the point: everything
 * before the gate has to earn the signup on its own.
 *
 * A server component so it can carry its own <title> and load its own
 * typeface. The console runs on a system stack; the landing page is the one
 * surface a stranger judges on looks, so it gets Manrope. The file is in the
 * repository (Latin subset, SIL OFL, see fonts/OFL.txt), so neither the build
 * nor the visitor's browser needs Google to be reachable.
 */

import type { Metadata } from "next";
import localFont from "next/font/local";

import { Landing } from "@/components/funnel/Landing";

const manrope = localFont({
  src: "./fonts/Manrope-latin-variable.woff2",
  weight: "200 800",
  display: "swap",
});

export const metadata: Metadata = {
  title: "VOXA AI — Give your business an AI employee",
  description:
    "Create your own AI calling agent in minutes. Describe your business, listen to it talk, and let it call your phone. No developer required.",
};

export default function LandingPage() {
  return (
    <div className={manrope.className}>
      <Landing />
    </div>
  );
}
