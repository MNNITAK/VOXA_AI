/** The public front page. Static, and asks for nothing. */

import type { Metadata } from "next";

import { Landing } from "@/components/funnel/Landing";

export const metadata: Metadata = {
  title: "Voxa AI: your assistant is a phone call away",
  description:
    "A personal assistant you call, and that calls you: reminders, wake-ups, notes and tasks by voice, in Indian languages. And phone agents for your business.",
};

export default function LandingPage() {
  return <Landing />;
}
