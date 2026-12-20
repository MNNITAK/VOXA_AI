"use client";

/** Moments with the assistant: what is said on the call, and what comes of it. */

import { AlarmClock, BellRing, ListChecks, MoonStar, NotebookPen } from "lucide-react";
import { useState } from "react";

type Said = ["you" | "voxa", string];

const MOMENTS: Array<{
  tab: string; Icon: typeof BellRing; lines: Said[]; result: string; detail: string; then: string;
}> = [
  {
    tab: "Remind me",
    Icon: BellRing,
    lines: [
      ["you", "Kal subah saat baje yaad dilana, Papa ki dawai leni hai."],
      ["voxa", "Theek hai. Kal subah 7 baje aapko call aayega: Papa ki dawai."],
      ["you", "Aur note kar lo, plumber ka kaam Saturday ko."],
      ["voxa", "Note kar liya. Aur kuch?"],
    ],
    result: "Papa ki dawai",
    detail: "Tomorrow, 7:00 am",
    then: "Your phone rings at seven. Say it’s done, or ask for more time.",
  },
  {
    tab: "Wake me up",
    Icon: AlarmClock,
    lines: [
      ["voxa", "Good morning! It’s six thirty. Time to get up."],
      ["you", "Paanch minute aur…"],
      ["voxa", "Okay, I’ll call you again in five minutes."],
    ],
    result: "Wake-up call",
    detail: "Moved to 6:35 am",
    then: "It calls again at the new time, and tries again if you don’t pick up.",
  },
  {
    tab: "Note this",
    Icon: NotebookPen,
    lines: [
      ["you", "Note down that the gas cylinder comes on Friday."],
      ["voxa", "Noted. Anything else?"],
      ["you", "When did I say the plumber is coming?"],
      ["voxa", "On Saturday."],
    ],
    result: "Gas cylinder",
    detail: "Comes on Friday",
    then: "Read it in Voxa, or just ask for it on your next call.",
  },
  {
    tab: "My list",
    Icon: ListChecks,
    lines: [
      ["you", "Aaj kya kya karna hai?"],
      ["voxa", "Do kaam baaki hain: bijli ka bill, aur Kota ki train book karni hai."],
      ["you", "Bill ho gaya."],
      ["voxa", "Badhiya, usse list se hata diya."],
    ],
    result: "Pay the electricity bill",
    detail: "Done",
    then: "One left: book the train to Kota.",
  },
  {
    tab: "While I sleep",
    Icon: MoonStar,
    lines: [
      ["you", "I’m going to sleep. Look at my open tasks and tell me what should come first tomorrow."],
      ["voxa", "I’ll work on it tonight. Your report will be ready in the morning."],
    ],
    result: "Overnight list",
    detail: "Report at 7:00 am",
    then: "You see what’s done. Anything you haven’t allowed waits for your yes.",
  },
];

export function Examples() {
  const [at, setAt] = useState(0);
  const { Icon, lines, result, detail, then } = MOMENTS[at];
  return (
    <div className="mt-10">
      <div role="group" aria-label="Examples" className="flex flex-wrap gap-2.5">
        {MOMENTS.map((moment, i) => (
          <button
            key={moment.tab}
            type="button"
            aria-pressed={i === at}
            onClick={() => setAt(i)}
            className={`inline-flex min-h-12 items-center gap-2 rounded-full px-5 text-[15px] font-semibold transition-colors ${
              i === at ? "bg-[#2b1c00] text-white" : "bg-white/45 hover:bg-white/75"
            }`}
          >
            <moment.Icon aria-hidden className="h-4 w-4" /> {moment.tab}
          </button>
        ))}
      </div>
      <div aria-live="polite" className="mt-6 grid gap-6 lg:min-h-[400px] lg:grid-cols-[minmax(0,1.35fr)_minmax(0,1fr)]">
        <Talk lines={lines} />
        <div className="night dawn flex flex-col justify-between gap-10 rounded-3xl p-7 sm:p-9">
          <span className="grid h-14 w-14 place-items-center rounded-2xl bg-[var(--sun)] text-[var(--sun-ink)]">
            <Icon aria-hidden className="h-7 w-7" />
          </span>
          <div>
            <p className="text-3xl font-bold leading-tight tracking-tight">{result}</p>
            <p className="mt-1 text-lg">{detail}</p>
            <p className="mt-5 leading-relaxed text-[var(--text-muted)]">{then}</p>
          </div>
        </div>
      </div>
    </div>
  );
}

/** An example conversation, and marked as one. */
export function Talk({ lines, caller = "You", agent = "Voxa" }: { lines: Said[]; caller?: string; agent?: string }) {
  return (
    <figure className="flex flex-col rounded-3xl bg-white p-5 text-[var(--text)] shadow-[0_18px_40px_rgba(43,28,0,0.16)] sm:p-7">
      <div className="space-y-3">
        {lines.map(([who, text]) => (
          <p
            key={text}
            className={
              who === "you"
                ? "ml-auto w-fit max-w-[85%] rounded-2xl rounded-br-md bg-[var(--surface-3)] px-4 py-3"
                : "w-fit max-w-[85%] rounded-2xl rounded-bl-md bg-[var(--accent)] px-4 py-3 text-white"
            }
          >
            <span className="block text-[13px] font-semibold opacity-80">{who === "you" ? caller : agent}</span>
            {text}
          </p>
        ))}
      </div>
      <figcaption className="mt-auto pt-5 text-[13px] text-[var(--text-muted)]">An example conversation</figcaption>
    </figure>
  );
}
