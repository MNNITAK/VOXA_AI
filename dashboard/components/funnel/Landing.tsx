/**
 * The public front page: the personal assistant first, then agents for a business.
 *
 * Everything it says is something the product does today. The conversations are
 * examples and say so; there are no customers, figures or prices to quote yet.
 * A server component with no script of its own, so it is fast on any phone.
 */

import {
  AlarmClock, AudioLines, BellRing, Check, FileText, MoonStar, NotebookPen, Phone, PhoneCall, PhoneOff, Sun, Users,
} from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";

const SIGNUP = "/start/signup";

const DAY = [
  { at: "6:30 am", Icon: AlarmClock, title: "Wakes you up", body: "It rings, and rings again if you don’t answer." },
  { at: "9:00 am", Icon: Sun, title: "Plans your morning", body: "A short call with today’s tasks and reminders, if you want one." },
  { at: "1:15 pm", Icon: BellRing, title: "Reminds you", body: "Not ready? Say “5 minute baad” and it calls again." },
  { at: "5:40 pm", Icon: NotebookPen, title: "Takes a note", body: "Call it and talk. The note is waiting when you log in." },
  { at: "11:00 pm", Icon: MoonStar, title: "Works overnight", body: "Leave a list before bed and get a report in the morning." },
];

const BUSINESS = [
  { Icon: PhoneCall, title: "Talks to your customers", body: "Answers questions from your own price list and FAQs, and takes down what the caller needs." },
  { Icon: Users, title: "Keeps every lead", body: "Who called, what they wanted and what to do next, saved after each call." },
  { Icon: FileText, title: "Shows you everything", body: "A transcript and a summary of every conversation." },
];

const LANGUAGES = [
  ["हिन्दी", "Hindi"], ["বাংলা", "Bengali"], ["தமிழ்", "Tamil"], ["తెలుగు", "Telugu"], ["मराठी", "Marathi"],
  ["ગુજરાતી", "Gujarati"], ["ಕನ್ನಡ", "Kannada"], ["മലയാളം", "Malayalam"], ["ਪੰਜਾਬੀ", "Punjabi"], ["ଓଡ଼ିଆ", "Odia"],
  ["English", "Indian English"],
];

const START = [
  { title: "Sign in with Google", body: "Nothing to install, no card." },
  { title: "Verify your phone", body: "A short call reads you a code. Then choose a PIN, so only you can hear your notes." },
  { title: "Call your assistant", body: "Say “remind me in ten minutes” and wait for the ring." },
];

const WRAP = "mx-auto w-full max-w-6xl px-5 sm:px-8";
const BUTTON = "inline-flex min-h-12 items-center justify-center gap-2 rounded-full px-6 text-[15px] font-semibold transition-colors";
const SUN = "bg-[var(--sun)] text-[var(--sun-ink)] hover:bg-[var(--sun-hover)]";
const H2 = "max-w-2xl text-balance text-3xl font-bold leading-[1.1] tracking-tight sm:text-[42px]";

export function Landing() {
  return (
    <div className="min-h-screen overflow-x-clip bg-white">
      <div className="night dawn relative overflow-hidden">
        <Hills />
        <header className={`${WRAP} relative flex items-center gap-5 py-5`}>
          <Link href="/start" className="flex items-center gap-2.5 text-lg font-bold tracking-tight">
            <span className="grid h-9 w-9 place-items-center rounded-xl bg-[var(--sun)] text-[var(--sun-ink)]">
              <AudioLines aria-hidden className="h-5 w-5" />
            </span>
            Voxa
          </Link>
          <nav aria-label="Main" className="ml-auto flex items-center gap-6 text-[15px] font-medium">
            <a href="#assistant" className="hidden hover:underline md:block">Your assistant</a>
            <a href="#business" className="hidden hover:underline md:block">For business</a>
            <Link href="/sign-in" className="rounded-full border border-[var(--border-strong)] px-5 py-2.5 hover:bg-white/10">
              Sign in
            </Link>
          </nav>
        </header>

        <div className={`${WRAP} relative grid items-center gap-12 pb-16 pt-8 lg:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)] lg:pb-0 lg:pt-10`}>
          <div className="lg:pb-24">
            <h1 className="text-balance text-[42px] font-extrabold leading-[1.04] tracking-tight sm:text-6xl">
              Your assistant is a phone call away
            </h1>
            <p className="mt-6 max-w-lg text-lg leading-relaxed text-[var(--text-muted)]">
              Call it and talk, in your own language. It takes notes, keeps your tasks, and rings you when it’s time.
            </p>
            <div className="mt-8 flex flex-wrap gap-3">
              <Link href={SIGNUP} className={`${BUTTON} ${SUN}`}>
                <Phone aria-hidden className="h-4 w-4" /> Get your assistant
              </Link>
              <a href="#business" className={`${BUTTON} border border-[var(--border-strong)] hover:bg-white/10`}>
                I run a business
              </a>
            </div>
          </div>
          <WakeUpPhone />
        </div>
      </div>

      <section id="assistant" className="scroll-mt-4 py-20 sm:py-24">
        <div className={WRAP}>
          <h2 className={H2}>It’s with you from the first alarm to lights out</h2>
          <ol className="mt-12 grid gap-x-6 gap-y-10 sm:grid-cols-2 lg:grid-cols-5">
            {DAY.map(({ at, Icon, title, body }) => (
              <li key={at} className="border-t-2 border-[var(--sun)] pt-5">
                <span className="flex items-center gap-2 text-sm font-semibold tabular-nums text-[var(--accent)]">
                  <Icon aria-hidden className="h-[18px] w-[18px]" /> {at}
                </span>
                <h3 className="mt-3 text-lg font-bold tracking-tight">{title}</h3>
                <p className="mt-1.5 text-[15px] leading-relaxed text-[var(--text-muted)]">{body}</p>
              </li>
            ))}
          </ol>
        </div>
      </section>

      <section className="bg-[var(--sun)] py-20 text-[var(--sun-ink)] sm:py-24">
        <div className={`${WRAP} grid items-center gap-12 lg:grid-cols-2`}>
          <div>
            <h2 className={H2}>Just say it the way you’d say it to a person</h2>
            <p className="mt-5 max-w-md text-lg leading-relaxed">
              No app to learn and no commands to remember. Mix Hindi and English if that is how you talk.
            </p>
            <p className="mt-5 flex max-w-md items-start gap-2.5 text-[15px] leading-relaxed">
              <Check aria-hidden className="mt-1 h-4 w-4 shrink-0" />
              Your PIN keeps your notes, tasks and reminders private, even if someone else has your phone.
            </p>
          </div>
          <Talk
            lines={[
              ["you", "Kal subah saat baje yaad dilana, Papa ki dawai leni hai."],
              ["voxa", "Theek hai. Kal subah 7 baje aapko call aayega: Papa ki dawai."],
              ["you", "Aur note kar lo, plumber ka kaam Saturday ko."],
              ["voxa", "Note kar liya. Aur kuch?"],
            ]}
          />
        </div>
      </section>

      <section id="business" className="scroll-mt-4 py-20 sm:py-24">
        <div className={WRAP}>
          <h2 className={H2}>Run a business? Give it someone who always picks up</h2>
          <p className="mt-5 max-w-2xl text-lg leading-relaxed text-[var(--text-muted)]">
            Describe your business, add your prices, and you have a phone agent that knows them. Try it on your own phone
            first. Calling customers is switched on once your workspace is approved.
          </p>
          <div className="mt-12 grid gap-12 lg:grid-cols-2 lg:items-center">
            <div className="rounded-3xl bg-[var(--accent)] p-5 sm:p-8">
              <Talk
                lines={[
                  ["you", "Hi, do you export cotton bedsheets to Germany?"],
                  ["voxa", "Yes, we do. Is this for retail or for hotels, and roughly how many sets?"],
                  ["you", "Hotels. Around 500 sets. Can I get a sample first?"],
                  ["voxa", "Of course. Which address should the sample go to?"],
                ]}
                caller="Buyer"
                agent="Your agent"
              />
            </div>
            <ul className="space-y-8">
              {BUSINESS.map(({ Icon, title, body }) => (
                <li key={title} className="flex gap-5">
                  <span className="grid h-12 w-12 shrink-0 place-items-center rounded-2xl bg-[var(--accent-soft)] text-[var(--accent)]">
                    <Icon aria-hidden className="h-[22px] w-[22px]" />
                  </span>
                  <div>
                    <h3 className="text-lg font-bold tracking-tight">{title}</h3>
                    <p className="mt-1 leading-relaxed text-[var(--text-muted)]">{body}</p>
                  </div>
                </li>
              ))}
              <li>
                <Link
                  href={SIGNUP}
                  className={`${BUTTON} bg-[var(--accent)] text-white hover:bg-[var(--accent-hover)]`}
                >
                  Build an agent
                </Link>
              </li>
            </ul>
          </div>
        </div>
      </section>

      <section className="border-t py-20 sm:py-24">
        <div className={WRAP}>
          <h2 className={H2}>It speaks your language</h2>
          <ul className="mt-10 flex flex-wrap gap-x-10 gap-y-7">
            {LANGUAGES.map(([native, name]) => (
              <li key={name}>
                <span className="block text-2xl font-bold sm:text-3xl">{native}</span>
                <span className="text-sm text-[var(--text-muted)]">{name}</span>
              </li>
            ))}
          </ul>
        </div>
      </section>

      <div className="night dawn">
        <section className={`${WRAP} py-20 sm:py-24`}>
          <h2 className={H2}>Your first call is about five minutes away</h2>
          <ol className="mt-12 grid gap-8 md:grid-cols-3">
            {START.map(({ title, body }, i) => (
              <li key={title}>
                <span className="grid h-10 w-10 place-items-center rounded-full bg-white/15 font-bold">{i + 1}</span>
                <h3 className="mt-4 text-lg font-bold tracking-tight">{title}</h3>
                <p className="mt-1.5 leading-relaxed text-[var(--text-muted)]">{body}</p>
              </li>
            ))}
          </ol>
          <Link href={SIGNUP} className={`${BUTTON} ${SUN} mt-12`}>Get your assistant</Link>
        </section>
        <footer className="border-t">
          <div className={`${WRAP} flex flex-wrap items-center gap-x-8 gap-y-3 py-7 text-sm text-[var(--text-muted)]`}>
            <span className="mr-auto font-semibold text-white">Voxa AI</span>
            <Link href="/legal/privacy" className="hover:underline">Privacy</Link>
            <Link href="/legal/terms" className="hover:underline">Terms</Link>
            <Link href="/sign-in" className="hover:underline">Sign in</Link>
          </div>
        </footer>
      </div>
    </div>
  );
}

/** The sun coming up behind the hills: the wake-up call on the phone in front of it. */
function Hills() {
  return (
    <svg
      aria-hidden
      viewBox="0 0 1440 420"
      preserveAspectRatio="xMidYMax slice"
      className="absolute inset-x-0 bottom-0 h-[420px] w-full"
    >
      <defs>
        <linearGradient id="sun" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="#ffd06a" />
          <stop offset="1" stopColor="#ff9a2e" />
        </linearGradient>
      </defs>
      <circle cx="1050" cy="250" r="225" fill="url(#sun)" />
      <path d="M0 300C210 220 380 250 560 292s330 18 520-42 280-20 360 22v148H0z" fill="#16706c" />
      <path d="M0 356c180-58 350-40 540-8s380 26 560-26 270-22 340 4v94H0z" fill="#0d565a" />
      <path d="M0 396c260-34 470-18 720-8s480-6 720-30v62H0z" fill="#083f43" />
    </svg>
  );
}

/** A picture of a phone, so its buttons are not buttons. */
function WakeUpPhone() {
  return (
    <div
      role="img"
      aria-label="A phone ringing at half past six with a wake-up call from Voxa"
      className="mx-auto w-[270px] rounded-[46px] bg-[#0c1718] p-3 shadow-[0_30px_60px_rgba(0,0,0,0.35)] lg:-mb-12 lg:w-[290px]"
    >
      <div className="flex h-[500px] flex-col items-center rounded-[36px] bg-[linear-gradient(180deg,#0d4b4f,#b9702a)] px-6 pb-16 pt-5 text-center text-white">
        <span className="h-6 w-24 rounded-full bg-[#0c1718]" />
        <p className="mt-9 text-[54px] font-bold leading-none tracking-tight tabular-nums">6:30</p>
        <p className="mt-2 text-sm">Good morning</p>
        <span className="relative mt-9 grid h-20 w-20 place-items-center rounded-full bg-[var(--sun)] text-[var(--sun-ink)]">
          <span className="pulse-ring absolute inset-0 text-[var(--sun)]" />
          <AudioLines className="relative h-9 w-9" />
        </span>
        <p className="mt-5 text-xl font-bold">Voxa</p>
        <p className="mt-1 text-sm">Your wake-up call</p>
        <div className="mt-auto flex w-full justify-between px-3">
          <span className="grid h-14 w-14 place-items-center rounded-full bg-[#d5392f]">
            <PhoneOff className="h-6 w-6" />
          </span>
          <span className="grid h-14 w-14 place-items-center rounded-full bg-[#15935f]">
            <Phone className="ringing h-6 w-6" />
          </span>
        </div>
      </div>
    </div>
  );
}

/** An example conversation, and marked as one. */
function Talk({
  lines, caller = "You", agent = "Voxa",
}: {
  lines: Array<["you" | "voxa", string]>; caller?: string; agent?: string;
}): ReactNode {
  return (
    <figure className="rounded-3xl bg-white p-5 text-[var(--text)] shadow-[0_18px_40px_rgba(43,28,0,0.16)] sm:p-7">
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
      <figcaption className="mt-5 text-[13px] text-[var(--text-muted)]">An example conversation</figcaption>
    </figure>
  );
}
