/**
 * The public front page: the personal assistant first, then agents for a business.
 *
 * Everything it says is something the product does today. The conversations are
 * examples and say so; there are no customers, figures or prices to quote yet.
 * Only the examples (`Examples.tsx`) need a script.
 */

import {
  AlarmClock, AudioLines, BellRing, Check, ChevronDown, FileText, MoonStar, NotebookPen, Package, Phone, PhoneCall,
  PhoneOff, Smile, Sun, Users, Wallet,
} from "lucide-react";
import Link from "next/link";

import { Examples, Talk } from "@/components/funnel/Examples";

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

const ERRANDS = [
  { Icon: Package, title: "The order is ready", says: "Tells the customer, and asks when they will come for it." },
  { Icon: Wallet, title: "A payment is due", says: "A polite reminder, and a note of when they say they will pay." },
  { Icon: Smile, title: "How was it?", says: "A short survey. The answers are saved with each call." },
  { Icon: PhoneCall, title: "Anything else", says: "Describe the call in your own words, and what a good result is." },
];

const QUESTIONS = [
  { q: "What does it cost?", a: "It is free to use right now. There are daily limits on calls and minutes, and you can see yours on the Usage page." },
  { q: "Which phones does it work with?", a: "Any phone with an Indian (+91) number, smartphone or not. There is nothing to install." },
  { q: "Is it a real person?", a: "No, it is an AI, and it says so if you ask. When an agent calls somebody for your business, it says that at the start." },
  { q: "What is kept from my calls?", a: "The text of the conversation and a short summary, in your own account. No audio is kept. Speech and text are processed by outside speech and language services." },
  { q: "What is the PIN for?", a: "When you call your assistant, you type it before it opens your notes, tasks and reminders." },
  { q: "Can my agent call my customers today?", a: "You can try it on your own phone straight away. Calls to other people need your workspace to be approved and a phone number of its own. Anyone who asks not to be called again is put on a do-not-call list." },
];

const LANGUAGES = [
  ["हिन्दी", "Hindi"], ["বাংলা", "Bengali"], ["தமிழ்", "Tamil"], ["తెలుగు", "Telugu"], ["मराठी", "Marathi"],
  ["ગુજરાતી", "Gujarati"], ["ಕನ್ನಡ", "Kannada"], ["മലയാളം", "Malayalam"], ["ਪੰਜਾਬੀ", "Punjabi"], ["ଓଡ଼ିଆ", "Odia"],
  ["English", "Indian English"],
];

const START = [
  { title: "Sign in with Google", body: "Nothing to install, no card." },
  { title: "Verify your phone", body: "A short call reads you a code. Then choose the PIN you’ll type when you call your assistant." },
  { title: "Call your assistant", body: "Say “remind me in ten minutes” and wait for the ring." },
];

const WRAP = "mx-auto w-full max-w-6xl px-5 sm:px-8";
const BUTTON = "inline-flex min-h-12 items-center justify-center gap-2 rounded-full px-6 text-[15px] font-semibold transition-colors";
const SUN = "bg-[var(--sun)] text-[var(--sun-ink)] hover:bg-[var(--sun-hover)]";
const H2 = "max-w-2xl text-balance text-3xl font-bold leading-[1.1] tracking-tight sm:text-[42px]";

export function Landing() {
  return (
    <div className="front min-h-screen overflow-x-clip">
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
              Call it and talk, in Hindi, English or a mix. It takes notes, keeps your tasks, and rings you when it’s time.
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
              <li key={at} className="border-t-2 pt-5" style={{ borderTopColor: "var(--sun)" }}>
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
        <div className={WRAP}>
          <h2 className={H2}>Just say it the way you’d say it to a person</h2>
          <p className="mt-5 max-w-xl text-lg leading-relaxed">
            No app to learn and no commands to remember. Pick a moment and see how the call goes.
          </p>
          <Examples />
        </div>
      </section>

      <section className="py-20 sm:py-24">
        <div className={WRAP}>
          <h2 className={H2}>Hang up, and it’s all written down</h2>
          <p className="mt-5 max-w-2xl text-lg leading-relaxed text-[var(--text-muted)]">
            What you said on the phone is waiting when you open Voxa: your reminders, your list, your notes, and what was
            said on each call.
          </p>
          <InsideTheApp />
        </div>
      </section>

      <section id="business" className="scroll-mt-4 border-t py-20 sm:py-24">
        <div className={WRAP}>
          <h2 className={H2}>Run a business? Build a phone agent that knows it</h2>
          <p className="mt-5 max-w-2xl text-lg leading-relaxed text-[var(--text-muted)]">
            Describe what you do, add your prices, and try it on your own phone straight away. For calls with customers,
            your workspace needs our approval and a phone number of its own.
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

      <section className="bg-[var(--surface-2)] py-20 sm:py-24">
        <div className={`${WRAP} grid gap-14 lg:grid-cols-2`}>
          <div>
            <h2 className={H2}>Hand over the calls you keep putting off</h2>
            <p className="mt-5 max-w-md text-lg leading-relaxed text-[var(--text-muted)]">
              Give your agent a list of people, and a reason for each call. It tries again if nobody picks up, and tells
              you how every call went.
            </p>
            <Bargain />
          </div>
          <ul className="divide-y">
            {ERRANDS.map(({ Icon, title, says }) => (
              <li key={title} className="flex gap-5 py-6 first:pt-0">
                <Icon aria-hidden className="mt-1 h-6 w-6 shrink-0 text-[var(--accent)]" />
                <div>
                  <h3 className="text-lg font-bold tracking-tight">{title}</h3>
                  <p className="mt-1 leading-relaxed text-[var(--text-muted)]">{says}</p>
                </div>
              </li>
            ))}
          </ul>
        </div>
      </section>

      <section className="py-20 sm:py-24">
        <div className={WRAP}>
          <h2 className={H2}>It speaks your language</h2>
          <p className="mt-5 max-w-2xl text-lg leading-relaxed text-[var(--text-muted)]">
            Build a business agent in any of these. Your assistant understands Hindi, English and Hinglish best today.
          </p>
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

      <section className="border-t py-20 sm:py-24">
        <div className={`${WRAP} grid gap-10 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.6fr)]`}>
          <h2 className={H2}>Good to know</h2>
          <div className="divide-y border-y">
            {QUESTIONS.map(({ q, a }) => (
              <details key={q} className="group">
                <summary className="flex min-h-16 cursor-pointer list-none items-center justify-between gap-6 py-4 text-lg font-semibold [&::-webkit-details-marker]:hidden">
                  {q}
                  <ChevronDown aria-hidden className="h-5 w-5 shrink-0 text-[var(--accent)] transition-transform group-open:rotate-180" />
                </summary>
                <p className="max-w-2xl pb-6 leading-relaxed text-[var(--text-muted)]">{a}</p>
              </details>
            ))}
          </div>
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

/** A picture of the app after a day of calls, in the app's own colours. */
function InsideTheApp() {
  return (
    <figure className="mt-12">
      <div
        role="img"
        aria-label="The Today page of Voxa, with reminders, tasks, a note and the transcript of a call"
        className="overflow-hidden rounded-2xl bg-[#08090c] text-[15px] text-[#e8eaf0] shadow-[0_30px_60px_rgba(20,39,42,0.28)]"
      >
        <div className="flex items-center gap-2.5 bg-[#12141b] px-5 py-4 font-bold">
          <span className="grid h-7 w-7 place-items-center rounded-lg bg-[#6366f1]">
            <AudioLines className="h-4 w-4 text-white" />
          </span>
          Today
        </div>
        <div className="grid gap-px bg-[#232734] md:grid-cols-2 [&>div]:bg-[#0d0f14] [&>div]:p-6">
          <div>
            <Panel Icon={BellRing}>Reminders</Panel>
            <Line end="Done">6:30 am · Wake-up call</Line>
            <Line end="Put off">1:15 pm · Call the bank</Line>
            <Line end="Scheduled">7:00 pm · Papa ki dawai</Line>
          </div>
          <div>
            <Panel Icon={Check}>Tasks</Panel>
            <Line done>Pay the electricity bill</Line>
            <Line done>Send the price list</Line>
            <Line>Book the train to Kota</Line>
          </div>
          <div>
            <Panel Icon={NotebookPen}>Notes</Panel>
            <p className="mt-4 leading-relaxed">The gas cylinder comes on Friday. Keep the empty one near the gate.</p>
            <p className="mt-2 text-[13px] text-[#9aa1b3]">From a call, 5:40 pm</p>
          </div>
          <div>
            <Panel Icon={FileText}>Last call</Panel>
            <p className="mt-4 leading-relaxed">
              <b>You:</b> Plumber ka kaam Saturday ko.
              <br />
              <b>Voxa:</b> Note kar liya. Aur kuch?
            </p>
            <p className="mt-2 text-[13px] text-[#9aa1b3]">Summary: one note added</p>
          </div>
        </div>
      </div>
      <figcaption className="mt-4 text-[13px] text-[var(--text-muted)]">Simplified, with sample entries</figcaption>
    </figure>
  );
}

function Panel({ Icon, children }: { Icon: typeof Phone; children: string }) {
  return (
    <p className="flex items-center gap-2.5 font-bold">
      <Icon className="h-[18px] w-[18px] text-[#9aa1ff]" /> {children}
    </p>
  );
}

function Line({ children, end, done }: { children: string; end?: string; done?: boolean }) {
  return (
    <p className="mt-4 flex items-center gap-3">
      {!end && (
        <span
          className={`grid h-5 w-5 shrink-0 place-items-center rounded-md ${done ? "bg-[#34d399] text-[#08090c]" : "bg-[#2f3443]"}`}
        >
          {done && <Check className="h-3.5 w-3.5" />}
        </span>
      )}
      <span className={done ? "text-[#9aa1b3] line-through" : ""}>{children}</span>
      {end && <span className="ml-auto shrink-0 rounded-md bg-[#191c25] px-2 py-1 text-[13px] text-[#c3c8d6]">{end}</span>}
    </p>
  );
}

const PRICES = [
  { label: "They ask", value: 62, colour: "var(--border-strong)" },
  { label: "Your limit", value: 55, colour: "var(--sun)" },
  { label: "Agreed", value: 52, colour: "var(--accent)" },
];

/** Bars from zero, so their lengths are the prices. */
function Bargain() {
  return (
    <figure className="mt-10 max-w-md rounded-3xl bg-white p-6 sm:p-7">
      <h3 className="text-lg font-bold tracking-tight">It can bargain, and never goes past your limit</h3>
      <dl className="mt-5 space-y-3">
        {PRICES.map(({ label, value, colour }) => (
          <div key={label} className="grid grid-cols-[84px_minmax(0,1fr)_40px] items-center gap-3">
            <dt className="text-sm text-[var(--text-muted)]">{label}</dt>
            <dd className="contents">
              <span aria-hidden className="h-5 rounded-r-md" style={{ width: `${(value / 62) * 100}%`, background: colour }} />
              <span className="text-right font-bold tabular-nums">₹{value}</span>
            </dd>
          </div>
        ))}
      </dl>
      <figcaption className="mt-5 text-[13px] text-[var(--text-muted)]">An example: rupees per metre of cotton</figcaption>
    </figure>
  );
}
