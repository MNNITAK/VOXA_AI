/** The public front page. Static, and asks for nothing. */

import type { Metadata } from "next";
import localFont from "next/font/local";

import { Landing } from "@/components/funnel/Landing";

// In the repository (Latin subset, SIL OFL, see fonts/OFL.txt), so neither the build
// nor a visitor's browser needs Google. Other scripts use the system's fonts.
const manrope = localFont({ src: "./fonts/Manrope-latin-variable.woff2", weight: "200 800", display: "swap" });

export const metadata: Metadata = {
  title: "Voxa AI: your assistant is a phone call away",
  description:
    "A personal assistant you call, and that calls you: reminders, wake-ups, notes and tasks by voice, in Indian languages. And phone agents for your business.",
};

export default function LandingPage() {
  return (
    <div className={manrope.className}>
      <Landing />
    </div>
  );
}
