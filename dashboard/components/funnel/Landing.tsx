/**
 * The public landing page.
 *
 * Written for someone who has never heard of a voice agent and does not want
 * to become technical to buy one. Every claim on this page is something the
 * product actually does today — the funnel behind it is short, and a landing
 * page that oversells is discovered within ninety seconds.
 *
 * Two deliberate choices worth knowing:
 *
 * The demos are *illustrations*, not live calls. The voice picker, the four
 * setup steps and the training panels replay scripted content; they do not hit
 * the control plane, because this page is served to signed-out visitors and a
 * real call needs an agent, a credential and a workspace. The genuine article
 * is one click away at /start/signup, and every primary button goes there.
 *
 * The palette is local. Tokens live under `.voxa` in globals.css rather than
 * on `:root` — the console is dark and stays dark, and a marketing page that
 * inherited it would read as an admin tool.
 */

"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { cx } from "@/components/ui";

/** Planned price per minute. The beta itself is free. */
const RATE = "$0.045";

/** Where every "create an agent" button goes. The gate is the next step. */
const SIGNUP = "/start/signup";

/* -------------------------------------------------------------------------
 *  Content
 * ---------------------------------------------------------------------- */

/**
 * Agent orbs.
 *
 * Each is a base colour with two or three offset blobs floated over it and an
 * edge vignette on top. A single radial gradient reads as a CSS circle; the
 * offset blobs are what make it read as a lit sphere, and the vignette is what
 * stops it looking like a sticker on the card.
 *
 * Every stop is a percentage, so one definition serves the 38px picker swatch
 * and the 56px hero without being redrawn. The film grain is not here — it
 * comes from `.voxa-orb` in globals.css, which every orb must also carry.
 *
 * Layer order is CSS order: the first entry sits nearest the viewer.
 */
const VIGNETTE = "radial-gradient(circle at 50% 50%, rgba(0,0,0,0) 52%, rgba(0,0,0,0.30) 100%)";

const orbFrom = (...blobs: string[]) => [VIGNETTE, ...blobs].join(", ");

const ORBS = {
  /** Vivid orange. Maya, and the agent answering in the hero call card. */
  warm: orbFrom(
    "radial-gradient(circle at 32% 22%, oklch(90% 0.12 78) 0%, transparent 56%)",
    "radial-gradient(circle at 74% 78%, oklch(56% 0.19 28) 0%, transparent 58%)",
    "radial-gradient(circle at 50% 48%, oklch(71% 0.20 47) 0%, oklch(57% 0.19 34) 100%)",
  ),
  /** Violet running to magenta and cyan — the most saturated of the set. */
  violet: orbFrom(
    "radial-gradient(circle at 26% 20%, oklch(82% 0.15 318) 0%, transparent 52%)",
    "radial-gradient(circle at 74% 32%, oklch(76% 0.15 352) 0%, transparent 48%)",
    "radial-gradient(circle at 28% 80%, oklch(72% 0.16 252) 0%, transparent 54%)",
    "radial-gradient(circle at 55% 55%, oklch(63% 0.20 297) 0%, oklch(49% 0.19 288) 100%)",
  ),
  /** Dark mahogany lit by a pale lilac edge. Reads serious next to the rest. */
  mahogany: orbFrom(
    "radial-gradient(circle at 14% 44%, oklch(86% 0.06 322) 0%, transparent 46%)",
    "radial-gradient(circle at 42% 20%, oklch(66% 0.09 26) 0%, transparent 52%)",
    "radial-gradient(circle at 60% 62%, oklch(40% 0.07 40) 0%, oklch(25% 0.05 32) 100%)",
  ),
  /** Pale sage. Kept light, and leaning on the vignette to hold its edge. */
  sage: orbFrom(
    "radial-gradient(circle at 34% 24%, oklch(96% 0.02 150) 0%, transparent 58%)",
    "radial-gradient(circle at 72% 74%, oklch(70% 0.05 168) 0%, transparent 56%)",
    "radial-gradient(circle at 50% 50%, oklch(87% 0.04 156) 0%, oklch(71% 0.05 164) 100%)",
  ),
} as const;

type ScriptLine = { text: string; agent: boolean };

const HERO_SCRIPT: Array<{ who: string } & ScriptLine> = [
  { who: "Caller", text: "Hi, I'd like to book an appointment for tomorrow.", agent: false },
  {
    who: "Maya",
    text: "Absolutely! We have openings at 11 AM and 3 PM. Which one works for you?",
    agent: true,
  },
  { who: "Caller", text: "3 PM is better. It's for a dental cleaning.", agent: false },
  {
    who: "Maya",
    text: "Done — 3 PM tomorrow for a cleaning. May I have your name so I can add it to the booking?",
    agent: true,
  },
];

const BEFORE_STEPS = [
  { label: "Find a developer or AI agency", cost: "2–4 weeks" },
  { label: "Explain your business, twice", cost: "" },
  { label: "Pay an upfront build fee", cost: "from ₹1,50,000" },
  { label: "Wait for the build", cost: "4–8 weeks" },
  { label: "Test, revise, wait again", cost: "" },
  { label: "Pay monthly maintenance", cost: "ongoing" },
  { label: "Call the developer to change a greeting", cost: "every time" },
];

const AFTER_STEPS = [
  { label: "Describe your business", time: "2 min" },
  { label: "Hear your agent on a real call", time: "1 min" },
  { label: "Configure it yourself", time: "10 min" },
  { label: "Point a phone number at it", time: "1 min" },
  { label: "Start receiving calls", time: "today" },
];

const VOICES = [
  {
    name: "Friendly Sarah",
    role: "Receptionist",
    langs: "English, Hindi",
    orb: ORBS.violet,
    traits: [
      { label: "Tone", value: "Warm, unhurried" },
      { label: "Best for", value: "Inbound calls" },
      { label: "Speed", value: "Natural pace" },
    ],
    script: [
      { text: "Thanks for calling Bloom Salon, this is Sarah. How can I help?", agent: true },
      { text: "Do you have anything Saturday morning?", agent: false },
      { text: "We do — 10:30 or 11:15 with Priya. Which suits you?", agent: true },
    ] as ScriptLine[],
  },
  {
    name: "Professional Alex",
    role: "Sales",
    langs: "English",
    orb: ORBS.mahogany,
    traits: [
      { label: "Tone", value: "Direct, polished" },
      { label: "Best for", value: "Outbound calls" },
      { label: "Speed", value: "Brisk" },
    ],
    script: [
      {
        text: "Hi Neha, Alex from Northline Realty — you asked about the 3BHK in Indiranagar.",
        agent: true,
      },
      { text: "Yes, is it still available?", agent: false },
      { text: "It is. I can hold a viewing Saturday at 4. Shall I book it?", agent: true },
    ] as ScriptLine[],
  },
  {
    name: "Warm Maya",
    role: "Customer support",
    langs: "English, Hindi, Tamil",
    orb: ORBS.warm,
    traits: [
      { label: "Tone", value: "Patient, reassuring" },
      { label: "Best for", value: "Support lines" },
      { label: "Speed", value: "Calm" },
    ],
    script: [
      { text: "Smile Dental, this is Maya. What can I do for you?", agent: true },
      { text: "My crown feels loose since last night.", agent: false },
      {
        text: "I'm sorry — that's uncomfortable. Dr. Rao has a slot at 9:40 tomorrow. Shall I hold it?",
        agent: true,
      },
    ] as ScriptLine[],
  },
  {
    name: "Confident James",
    role: "Lead qualification",
    langs: "English",
    orb: ORBS.sage,
    traits: [
      { label: "Tone", value: "Crisp, curious" },
      { label: "Best for", value: "Enquiry triage" },
      { label: "Speed", value: "Efficient" },
    ],
    script: [
      {
        text: "Thanks for the enquiry! Quick question — is this for your home or your business?",
        agent: true,
      },
      { text: "For our office, about 40 people.", agent: false },
      { text: "Perfect. I'll route you to our commercial team and book a call this week.", agent: true },
    ] as ScriptLine[],
  },
];

const swatch = (gradient: string) => ({ background: gradient });

const INDUSTRIES = [
  {
    title: "Healthcare",
    desc: "Answer every call and book appointments, even during procedures.",
    g: "radial-gradient(circle at 32% 28%, oklch(92% 0.05 200), oklch(74% 0.12 205))",
  },
  {
    title: "Real estate",
    desc: "Qualify every property enquiry and schedule the site visit.",
    g: "radial-gradient(circle at 32% 28%, oklch(90% 0.07 50), oklch(72% 0.16 40))",
  },
  {
    title: "Restaurants",
    desc: "Take reservations and answer the same five questions, endlessly.",
    g: "radial-gradient(circle at 32% 28%, oklch(90% 0.06 300), oklch(72% 0.14 285))",
  },
  {
    title: "Education",
    desc: "Answer admission enquiries and follow up with every student.",
    g: "radial-gradient(circle at 32% 28%, oklch(92% 0.05 150), oklch(72% 0.13 150))",
  },
  {
    title: "Local services",
    desc: "Handle enquiries and book jobs while you are on site.",
    g: "radial-gradient(circle at 32% 28%, oklch(90% 0.05 100), oklch(70% 0.11 110))",
  },
];

const STEPS = [
  { title: "Tell us about your business", sub: "A paragraph in plain English is the whole brief." },
  { title: "Get your first call", sub: "VOXA rings your phone so you can hear your agent." },
  { title: "Make it yours", sub: "Choose its voice and languages, then give it a number." },
  { title: "Let it work", sub: "Calls answered, records written, you get the summary." },
];

const BUSINESS_TEXT =
  "We are a dental clinic in Bangalore, open Monday to Saturday, 9 AM to 7 PM. We do cleanings, root canals and cosmetic dentistry. Most callers want to book an appointment or ask about prices.";

const NUMBERS = [
  { value: "+91 80 4718 2290", city: "Bangalore", chosen: true },
  { value: "+91 80 4718 3341", city: "Bangalore", chosen: false },
  { value: "+91 22 6817 0094", city: "Mumbai", chosen: false },
];

const DUTY_STATS = [
  { label: "Calls answered", value: "184" },
  { label: "Appointments booked", value: "41" },
  { label: "Missed calls", value: "0" },
];

const TOPICS = [
  {
    title: "About your business",
    prompt: "Tell your employee everything they need to know.",
    example:
      "Smile Dental Clinic, Indiranagar. Open Mon–Sat 9–7. Cleaning ₹800, root canal from ₹6,000. Dr. Rao takes cosmetic cases. Parking behind the building.",
    chips: ["Services", "Prices", "Hours", "Location"],
    explain:
      "Anything you would tell a new receptionist on day one. Your agent reads it before every call.",
  },
  {
    title: "How it should talk",
    prompt: "Should it sound friendly, professional, energetic or calm?",
    example: "Warm and unhurried. Uses the caller's first name once. Never rushes an elderly caller.",
    chips: ["Friendly", "Professional", "Casual", "Energetic"],
    explain:
      "This sets the personality of the voice — the same words, said the way your business would say them.",
  },
  {
    title: "Languages",
    prompt: "What languages should your employee speak?",
    example: "Start in English. If the caller replies in Hindi or Tamil, continue in that language.",
    chips: ["English", "Hindi", "Tamil", "+17 more"],
    explain: "Your agent can switch language mid-call, so callers never have to repeat themselves.",
  },
  {
    title: "Greeting",
    prompt: "What should your employee say when someone calls?",
    example: '"Smile Dental Clinic, this is Maya. How can I help you today?"',
    chips: ["Name the business", "Name the agent", "Offer help"],
    explain:
      "The first line every caller hears. Change it any time — it takes effect on the next call.",
  },
  {
    title: "What it should remember",
    prompt: "What information should your employee remember about customers?",
    example:
      "Name, phone number, treatment they asked about, preferred day and time, whether they are a returning patient.",
    chips: ["Name", "Reason for call", "Preferred time", "Returning?"],
    explain:
      "Whatever you tick here is saved to the customer record, so the next call starts where the last one ended.",
  },
  {
    title: "What it should never do",
    prompt: "Tell your employee what it should avoid saying or doing.",
    example:
      "Never quote a final treatment price. Never give medical advice. Transfer anything about an ongoing complaint to the clinic manager.",
    chips: ["No pricing promises", "No advice", "Escalate complaints"],
    explain:
      "Hard limits your agent will not cross, even if a caller pushes. This is how you stay safe.",
  },
];

/** Status pill colours, by hue. Kept as a helper so the set stays consistent. */
const tag = (hue: number) => ({
  background: `oklch(94% 0.04 ${hue})`,
  color: `oklch(45% 0.13 ${hue})`,
});

const PRODUCTS = [
  {
    name: "Voxa Business",
    status: "Ready to try",
    hue: 150,
    desc: "Phone agents that answer and call your customers in Indian languages, and keep a transcript, a summary and a contact record for every conversation.",
  },
  {
    name: "Voxa Personal",
    status: "Coming during the beta",
    hue: 40,
    desc: "Your own assistant on the phone. Call it to note things down; it calls you with reminders and wake-ups, and works through a list while you sleep.",
  },
];

const CRM_ROWS = [
  { name: "Rahul Sharma", want: "Root canal consultation", status: "Hot lead", time: "4:32 PM", hue: 40 },
  { name: "Ananya Iyer", want: "Cleaning, asked about Saturday", status: "Booked", time: "3:58 PM", hue: 150 },
  { name: "Mohammed Faiz", want: "Price for braces", status: "Follow up", time: "2:15 PM", hue: 255 },
  { name: "Sneha Kulkarni", want: "Rescheduled Thursday visit", status: "Handled", time: "12:40 PM", hue: 200 },
  { name: "Vikram Desai", want: "Asked for directions and parking", status: "Handled", time: "11:02 AM", hue: 200 },
];

const RECORD_FIELDS = [
  { label: "Interested in", value: "Dental consultation — root canal" },
  {
    label: "AI summary",
    value:
      '"Customer wants a root canal consultation and requested an appointment this Saturday. Asked whether EMI is available."',
  },
  { label: "Appointment", value: "Saturday 11:00 AM — pending confirmation" },
  { label: "Conversation history", value: "2 calls · first contact 9 Aug · transcript and recording saved" },
];

const LIVE_CALLS = [
  { caller: "+91 98•••• ••17", agent: "Maya · Front desk", duration: "2:14", status: "Booking" },
  { caller: "+91 76•••• ••08", agent: "Maya · Front desk", duration: "0:48", status: "Pricing" },
  { caller: "+91 99•••• ••63", agent: "Alex · Outbound", duration: "3:31", status: "Qualifying" },
];

const CONTROLS = [
  { title: "Voice", help: "Choose how your employee sounds.", value: "Warm Maya" },
  { title: "Language", help: "Choose the languages it speaks.", value: "EN, HI, TA" },
  { title: "Personality", help: "Friendly, professional, casual or energetic.", value: "Friendly" },
  { title: "Greeting", help: "How it answers the phone.", value: "Custom" },
  { title: "Memory", help: "What it remembers about callers.", value: "4 fields" },
  { title: "Knowledge", help: "Information about your business.", value: "12 notes" },
  { title: "Working hours", help: "When it answers calls.", value: "Mon–Sat, 24h" },
  { title: "Human handoff", help: "When it should transfer to you.", value: "Complaints" },
];

const USE_CASES = [
  {
    title: "Clinics",
    desc: "Book appointments while you sleep.",
    g: "radial-gradient(circle at 32% 28%, oklch(92% 0.05 200), oklch(74% 0.12 205))",
  },
  {
    title: "Real estate",
    desc: "Qualify every property enquiry automatically.",
    g: "radial-gradient(circle at 32% 28%, oklch(90% 0.07 50), oklch(72% 0.16 40))",
  },
  {
    title: "Restaurants",
    desc: "Take reservations without keeping someone on the phone.",
    g: "radial-gradient(circle at 32% 28%, oklch(90% 0.06 300), oklch(72% 0.14 285))",
  },
  {
    title: "Salons",
    desc: "Book customers while your team focuses on clients.",
    g: "radial-gradient(circle at 32% 28%, oklch(92% 0.05 340), oklch(74% 0.12 340))",
  },
  {
    title: "Education",
    desc: "Answer student enquiries instantly.",
    g: "radial-gradient(circle at 32% 28%, oklch(92% 0.05 150), oklch(72% 0.13 150))",
  },
  {
    title: "Local businesses",
    desc: "Never miss another customer call.",
    g: "radial-gradient(circle at 32% 28%, oklch(90% 0.05 100), oklch(70% 0.11 110))",
  },
];

const TRAD_COSTS = [
  { label: "Developer or agency build", value: "from ₹1,50,000" },
  { label: "Setup and integration", value: "one-off" },
  { label: "Monthly maintenance", value: "ongoing" },
  { label: "Infrastructure and AI usage", value: "billed separately" },
];

const INCLUDED = [
  "Agent builder and training",
  "Customer records and call history",
  "Live monitoring and analytics",
  "Automatic provider failover",
];

const TRUST_ITEMS = [
  {
    title: "Your data stays yours",
    desc: "Call recordings, transcripts and customer records belong to your business and are never sold or shared.",
    c: "oklch(65% 0.15 300)",
  },
  {
    title: "Encrypted at rest",
    desc: "Provider credentials live in an encrypted vault, and there is no endpoint anywhere that hands a stored secret back.",
    c: "oklch(68% 0.15 45)",
  },
  {
    title: "Every modality has a backup",
    desc: "Speech, voice and language each run as an ordered chain, so one vendor having a bad day does not take your phone down.",
    c: "oklch(64% 0.13 200)",
  },
  {
    title: "Failover is already warmed up",
    desc: "A provider that fails once is benched for the calls that follow, rather than being rediscovered by every caller in the queue.",
    c: "oklch(62% 0.14 145)",
  },
  {
    title: "You can always take over",
    desc: "Watch any call live, hang up from the browser, or set rules for when it should transfer to a human.",
    c: "oklch(66% 0.14 25)",
  },
  {
    title: "It refuses rather than improvises",
    desc: "An agent with a missing credential, or a number with nobody assigned, declines the call instead of answering with silence.",
    c: "oklch(60% 0.13 255)",
  },
];

const FOOTER_LINKS = [
  ["How it works", "#how"],
  ["Use cases", "#usecases"],
  ["Pricing", "#pricing"],
  ["Safety", "#trust"],
];

/* -------------------------------------------------------------------------
 *  Pieces
 * ---------------------------------------------------------------------- */

function Logo({ size = 18 }: { size?: number }) {
  const bars = [0.5, 1, 0.72];
  return (
    <span className="flex shrink-0 items-end gap-[2px]" style={{ height: size }} aria-hidden>
      {bars.map((f, i) => (
        <span
          key={i}
          className="rounded-[2px] bg-[var(--v-ink)]"
          style={{ width: 3, height: size * f }}
        />
      ))}
    </span>
  );
}

/** A live-ish dot. Decorative — the pulse says "in progress", nothing more. */
function LiveDot({ colour = "oklch(65% 0.16 145)" }: { colour?: string }) {
  return (
    <span
      className="inline-block h-[7px] w-[7px] shrink-0 rounded-full"
      style={{ background: colour, animation: "voxa-pulse 1.5s ease-in-out infinite" }}
    />
  );
}

/**
 * Audio bars.
 *
 * Heights are a deterministic function of index and seed rather than random:
 * a random height per render would flicker, and it would differ between the
 * server render and the first client render.
 */
function Wave({
  count,
  amp,
  seed,
  active,
}: {
  count: number;
  amp: number;
  seed: number;
  active: boolean;
}) {
  return (
    <div className="flex flex-1 items-end gap-[3px] overflow-hidden" style={{ height: amp + 4 }}>
      {Array.from({ length: count }, (_, i) => {
        const height = active ? amp * (0.35 + 0.65 * Math.abs(Math.sin((i + seed) * 1.1))) : 5;
        return (
          <span
            key={i}
            className="shrink-0 rounded-[2px]"
            style={{
              width: 3,
              height: Math.round(height),
              transformOrigin: "bottom",
              background: active ? "oklch(68% 0.13 40)" : "#d9d5cd",
              animation: active
                ? `voxa-wave ${(0.7 + (i % 5) * 0.12).toFixed(2)}s ease-in-out infinite`
                : undefined,
              animationDelay: active ? `${(i * 0.045).toFixed(2)}s` : undefined,
            }}
          />
        );
      })}
    </div>
  );
}

function Bubble({ who, text, agent }: { who?: string; text: string; agent: boolean }) {
  return (
    <div
      className={cx("flex", agent ? "justify-start" : "justify-end")}
      style={{ animation: "voxa-rise 400ms ease both" }}
    >
      <div
        className={cx(
          "max-w-[82%] rounded-2xl px-4 py-3 text-sm leading-relaxed",
          agent
            ? "rounded-bl-[5px] bg-[#f4f2ee] text-[var(--v-ink)]"
            : "rounded-br-[5px] bg-[var(--v-ink)] text-[#f2f0ec]",
        )}
      >
        {who && (
          <div
            className={cx(
              "mb-1.5 text-[11px] font-bold uppercase tracking-[0.06em]",
              agent ? "text-[var(--v-dim)]" : "text-[#8d877e]",
            )}
          >
            {who}
          </div>
        )}
        {text}
      </div>
    </div>
  );
}

function Section({
  id,
  title,
  lede,
  children,
  className,
}: {
  id?: string;
  title?: string;
  lede?: string;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <section id={id} className={cx("px-6 pb-24 sm:px-10 lg:px-14", className)}>
      <div className="mx-auto max-w-[1280px]">
        {title && (
          <h2 className="max-w-3xl text-balance text-3xl font-bold leading-[1.08] tracking-[-0.03em] sm:text-4xl lg:text-[48px]">
            {title}
          </h2>
        )}
        {lede && <p className="mt-3 text-lg text-[var(--v-muted)]">{lede}</p>}
        <div className={cx(title || lede ? "mt-9" : "")}>{children}</div>
      </div>
    </section>
  );
}

/** Pill button. `tone` picks the two treatments the design uses everywhere. */
function Pill({
  href,
  children,
  tone = "light",
  className,
}: {
  href: string;
  children: React.ReactNode;
  tone?: "dark" | "light" | "cream";
  className?: string;
}) {
  const tones = {
    dark: "bg-[var(--v-ink)] text-[#f7f6f4] hover:bg-black",
    light: "bg-white text-[var(--v-ink)] border border-[var(--v-line-strong)] hover:border-[var(--v-ink)]",
    cream: "bg-[#f2f0ec] text-[var(--v-ink)] hover:bg-white",
  } as const;

  const inner = (
    <span
      className={cx(
        "inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-full px-6 py-3.5 text-[15px] font-semibold transition-colors",
        tones[tone],
        className,
      )}
    >
      {children}
    </span>
  );

  // In-page anchors stay anchors; route changes go through the router.
  return href.startsWith("#") ? <a href={href}>{inner}</a> : <Link href={href}>{inner}</Link>;
}

const fmt = (sec: number) => `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;

/* -------------------------------------------------------------------------
 *  Page
 * ---------------------------------------------------------------------- */

export function Landing() {
  const [tick, setTick] = useState(0);
  const [typed, setTyped] = useState(0);
  const [voice, setVoice] = useState(2); // Warm Maya — the one the hero shows
  const [step, setStep] = useState(0);
  const [topic, setTopic] = useState(0);
  const [calling, setCalling] = useState(true);

  // Two clocks: a one-second tick that drives every timer and the hero
  // transcript, and a faster one for the typewriter. Both start only after
  // mount, so the server render and the first client render agree.
  useEffect(() => {
    const t = setInterval(() => setTick((n) => n + 1), 1000);
    const ty = setInterval(() => setTyped((n) => n + 2), 55);
    return () => {
      clearInterval(t);
      clearInterval(ty);
    };
  }, []);

  const cyclePos = tick % 12;
  // Opens on two lines rather than one. The reveal is the point of the card,
  // but a single bubble above 200px of empty space is what a visitor actually
  // sees on arrival, and it reads as a card that failed to load.
  const heroShown = Math.min(HERO_SCRIPT.length, Math.floor(cyclePos / 2) + 2);
  const activeVoice = VOICES[voice];
  const activeTopic = TOPICS[topic];
  const typedLen = step === 0 ? Math.min(BUSINESS_TEXT.length, typed % (BUSINESS_TEXT.length + 40)) : BUSINESS_TEXT.length;

  // No `font-sans` on the root below: that token is the console's system
  // stack, and setting it would override the Manrope the page wrapper supplies.
  return (
    <div className="voxa min-h-dvh overflow-x-hidden antialiased">
      {/* ---- nav ------------------------------------------------------- */}
      <nav className="sticky top-0 z-50 flex items-center justify-between gap-5 border-b border-[rgba(13,12,11,0.06)] bg-[rgba(247,246,244,0.9)] px-6 py-4 backdrop-blur-md sm:px-10 lg:px-8">
        <div className="flex min-w-0 items-center gap-7">
          <Link href="/start" className="flex shrink-0 items-center gap-2.5">
            <Logo />
            <span className="whitespace-nowrap text-xl font-extrabold tracking-[-0.03em]">
              VOXA AI
            </span>
          </Link>
          <div className="hidden items-center gap-4 text-sm font-medium text-[var(--v-body)] lg:flex">
            {[
              ["Product", "#product"],
              ["How it works", "#how"],
              ["Use cases", "#usecases"],
              ["Pricing", "#pricing"],
              ["Resources", "#trust"],
            ].map(([label, href]) => (
              <a key={href} href={href} className="whitespace-nowrap hover:text-black">
                {label}
              </a>
            ))}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2.5">
          <a
            href="#demo"
            className="hidden whitespace-nowrap rounded-full border border-[var(--v-line-strong)] bg-white px-5 py-2.5 text-sm font-semibold transition-colors hover:border-[var(--v-ink)] sm:inline-block"
          >
            See a sample call
          </a>
          <Link
            href={SIGNUP}
            className="whitespace-nowrap rounded-full bg-[var(--v-ink)] px-5 py-2.5 text-sm font-semibold text-[#f7f6f4] transition-colors hover:bg-black"
          >
            Create your AI →
          </Link>
        </div>
      </nav>

      {/* ---- hero ------------------------------------------------------ */}
      <section className="px-6 pb-14 pt-16 sm:px-10 lg:px-14 lg:pt-20">
        <div className="mx-auto grid max-w-[1280px] items-center gap-14 lg:grid-cols-[1.05fr_0.95fr]">
          <div>
            <div className="mb-6 inline-flex items-center gap-2 rounded-full border border-[rgba(13,12,11,0.1)] bg-white px-3.5 py-[7px] text-[13px] font-semibold text-[var(--v-body)]">
              <LiveDot />
              No developer required
            </div>
            <h1 className="text-balance text-[44px] font-bold leading-[1.02] tracking-[-0.035em] sm:text-6xl lg:text-[72px]">
              Give your business
              <br />
              an AI employee.
            </h1>
            <p className="mt-5 max-w-[500px] text-pretty text-xl leading-[1.5] text-[var(--v-body)]">
              Create your own AI calling agent in minutes. Describe your business, listen to it
              talk, put it on a phone number. That&apos;s the whole setup.
            </p>
            <p className="mt-3.5 text-base text-[var(--v-muted)]">
              Free during the beta.{" "}
              <strong className="text-[var(--v-ink)]">+91 numbers only in this beta</strong>;
              browser calls work from anywhere.
            </p>
            <div className="mt-7 flex flex-wrap gap-3">
              <Pill href={SIGNUP} tone="dark">
                Create my AI agent →
              </Pill>
              <Pill href="#demo">See a sample call</Pill>
            </div>
          </div>

          {/* live call card */}
          <div className="relative overflow-hidden rounded-[26px] border border-[var(--v-line)] bg-white p-6 shadow-[0_30px_70px_rgba(13,12,11,0.10)]">
            <div
              className="pointer-events-none absolute -right-[70px] -top-[90px] h-[260px] w-[260px] rounded-full"
              style={{
                background:
                  "radial-gradient(circle at 40% 40%, oklch(82% 0.11 40 / 0.4), oklch(74% 0.12 300 / 0.22) 55%, transparent 72%)",
              }}
            />
            <div className="relative mb-5 flex items-center justify-between gap-3">
              <div className="flex items-center gap-3">
                <span className="voxa-orb h-11 w-11 shrink-0" style={{ backgroundImage: ORBS.warm }} />
                <div>
                  <div className="text-[15px] font-bold">Maya · Front desk</div>
                  <div className="text-xs text-[var(--v-muted)]">Smile Dental Clinic</div>
                </div>
              </div>
              <div className="text-right">
                <div className="inline-flex items-center gap-1.5 text-xs font-semibold text-[oklch(52%_0.14_145)]">
                  <LiveDot />
                  Sample call
                </div>
                <div className="text-xs tabular-nums text-[var(--v-dim)]">{fmt(120 + cyclePos)}</div>
              </div>
            </div>

            <div className="relative flex min-h-[260px] flex-col gap-3">
              {HERO_SCRIPT.slice(0, heroShown).map((line) => (
                <Bubble key={line.text} who={line.who} text={line.text} agent={line.agent} />
              ))}
            </div>

            <div className="relative mt-5 flex items-center gap-3.5 border-t border-[var(--v-line)] pt-4">
              <Wave count={30} amp={26} seed={tick} active />
              <span className="whitespace-nowrap text-xs text-[var(--v-muted)]">English · Hindi</span>
            </div>
          </div>
        </div>
      </section>

      {/* ---- two products ---------------------------------------------- */}
      <section id="products" className="px-6 pb-10 sm:px-10 lg:px-14">
        <div className="mx-auto grid max-w-[1280px] gap-5 lg:grid-cols-2">
          {PRODUCTS.map((p) => (
            <div key={p.name} className="rounded-[22px] border border-[var(--v-line)] bg-white p-8">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <h2 className="text-2xl font-bold tracking-[-0.02em]">{p.name}</h2>
                <span className="rounded-full px-3 py-1 text-xs font-bold" style={tag(p.hue)}>
                  {p.status}
                </span>
              </div>
              <p className="mt-3 text-pretty leading-relaxed text-[var(--v-muted)]">{p.desc}</p>
            </div>
          ))}
        </div>
      </section>

      {/* ---- before / after -------------------------------------------- */}
      <Section
        title="Stop hiring developers to build a phone agent."
        lede="VOXA lets you create one yourself — in an afternoon, not a quarter."
        className="pt-14"
      >
        <div className="grid gap-5 lg:grid-cols-2">
          <div className="rounded-[22px] bg-[var(--v-surface-4)] p-8">
            <div className="mb-5 text-[13px] font-bold uppercase tracking-[0.08em] text-[var(--v-dim)]">
              Before VOXA
            </div>
            <div className="flex flex-col gap-2.5">
              {BEFORE_STEPS.map((s) => (
                <div
                  key={s.label}
                  className="flex items-center gap-3 rounded-xl border border-dashed border-[rgba(13,12,11,0.18)] bg-white/55 px-4 py-3 text-[15px] text-[var(--v-muted)]"
                >
                  <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[#b9b2a8]" />
                  <span className="min-w-0">{s.label}</span>
                  <span className="ml-auto whitespace-nowrap text-xs text-[var(--v-dim)]">
                    {s.cost}
                  </span>
                </div>
              ))}
            </div>
          </div>

          <div className="relative overflow-hidden rounded-[22px] bg-[var(--v-ink)] p-8 text-[#f2f0ec]">
            <div
              className="pointer-events-none absolute -bottom-[120px] -right-20 h-[320px] w-[320px] rounded-full"
              style={{ background: "radial-gradient(circle, oklch(72% 0.14 40 / 0.35), transparent 70%)" }}
            />
            <div className="relative mb-5 text-[13px] font-bold uppercase tracking-[0.08em] text-[#8d877e]">
              With VOXA
            </div>
            <div className="relative flex flex-col gap-2.5">
              {AFTER_STEPS.map((s, i) => (
                <div
                  key={s.label}
                  className="flex items-center gap-3 rounded-xl bg-white/[0.07] px-4 py-3 text-[15px] font-medium"
                >
                  <span className="flex h-[22px] w-[22px] shrink-0 items-center justify-center rounded-full bg-white/[0.12] text-[11px] font-bold">
                    {i + 1}
                  </span>
                  <span className="min-w-0">{s.label}</span>
                  <span className="ml-auto whitespace-nowrap text-xs text-[#b3ada3]">{s.time}</span>
                </div>
              ))}
            </div>
          </div>
        </div>
      </Section>

      {/* ---- try before you buy ---------------------------------------- */}
      <section id="demo" className="px-6 pb-24 sm:px-10 lg:px-14">
        <div className="mx-auto max-w-[1280px] rounded-[26px] bg-[var(--v-surface-2)] p-6 sm:p-10">
          <h2 className="text-balance text-3xl font-bold leading-[1.08] tracking-[-0.03em] sm:text-4xl lg:text-[48px]">
            See how one handles a call.
          </h2>
          <p className="mt-3 text-lg text-[var(--v-muted)]">
            Pick a voice and read how it handles a real call — then build your own and talk to it
            for real.
          </p>

          <div className="mt-9 grid gap-6 lg:grid-cols-[320px_minmax(0,1fr)]">
            <div className="flex flex-col gap-2.5">
              {VOICES.map((v, i) => (
                <button
                  key={v.name}
                  onClick={() => {
                    setVoice(i);
                    setCalling(true);
                  }}
                  className={cx(
                    "flex items-center gap-3.5 rounded-2xl px-4 py-4 text-left transition-all",
                    i === voice
                      ? "border border-[rgba(13,12,11,0.14)] bg-white shadow-[0_6px_18px_rgba(13,12,11,0.07)]"
                      : "border border-[rgba(13,12,11,0.1)] bg-transparent hover:bg-white/50",
                  )}
                >
                  <span
                    className="voxa-orb h-[38px] w-[38px] shrink-0"
                    style={{ backgroundImage: v.orb }}
                  />
                  <span className="min-w-0">
                    <span className="block text-base font-bold">{v.name}</span>
                    <span className="block text-[13px] text-[var(--v-muted)]">{v.role}</span>
                  </span>
                </button>
              ))}
            </div>

            <div className="grid min-w-0 gap-5 rounded-[20px] border border-[var(--v-line)] bg-white p-6 sm:p-7">
              <div className="flex flex-wrap items-center justify-between gap-4">
                <div className="flex items-center gap-3.5">
                  <span
                    className="voxa-orb h-14 w-14 shrink-0"
                    style={{ backgroundImage: activeVoice.orb, animation: "voxa-floaty 7s ease-in-out infinite" }}
                  />
                  <div>
                    <div className="text-[22px] font-bold tracking-[-0.02em]">{activeVoice.name}</div>
                    <div className="text-sm text-[var(--v-muted)]">
                      {activeVoice.role} · {activeVoice.langs}
                    </div>
                  </div>
                </div>
                <button
                  onClick={() => setCalling((c) => !c)}
                  className={cx(
                    "whitespace-nowrap rounded-full border px-6 py-3 text-sm font-semibold transition-colors",
                    calling
                      ? "border-[var(--v-line-strong)] bg-white text-[var(--v-ink)]"
                      : "border-[var(--v-ink)] bg-[var(--v-ink)] text-[#f7f6f4]",
                  )}
                >
                  {calling ? "Pause" : "Play"}
                </button>
              </div>

              <div className="flex items-center gap-4 rounded-2xl bg-[var(--v-surface-3)] px-4 py-4">
                <Wave count={38} amp={30} seed={voice * 3} active={calling} />
                <span className="whitespace-nowrap text-[13px] tabular-nums text-[var(--v-muted)]">
                  {fmt(calling ? tick % 180 : 0)}
                </span>
              </div>

              <div className="flex flex-col gap-2.5">
                {activeVoice.script.map((line) => (
                  <Bubble key={line.text} text={line.text} agent={line.agent} />
                ))}
              </div>

              <div className="flex flex-wrap gap-5 border-t border-[rgba(13,12,11,0.07)] pt-4">
                {activeVoice.traits.map((t) => (
                  <div key={t.label} className="min-w-0">
                    <div className="text-[11px] uppercase tracking-[0.07em] text-[var(--v-dim)]">
                      {t.label}
                    </div>
                    <div className="text-sm font-semibold">{t.value}</div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* ---- industries ------------------------------------------------- */}
      <Section
        id="product"
        title="What would your AI employee do for you?"
        lede="Same product. Trained on your business, in your words."
      >
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5">
          {INDUSTRIES.map((i) => (
            <div
              key={i.title}
              className="rounded-[18px] border border-[var(--v-line)] bg-white p-6 transition-all hover:-translate-y-[3px] hover:border-[rgba(13,12,11,0.3)]"
            >
              <div className="mb-4 h-9 w-9 rounded-full" style={swatch(i.g)} />
              <div className="mb-2 text-[17px] font-bold">{i.title}</div>
              <div className="text-sm leading-relaxed text-[var(--v-muted)]">{i.desc}</div>
            </div>
          ))}
        </div>
        <div className="mt-8">
          <Pill href={SIGNUP} tone="dark">
            Create my AI employee →
          </Pill>
        </div>
      </Section>

      {/* ---- how it works ----------------------------------------------- */}
      <Section
        id="how"
        title="Four steps. No technical words."
        lede="Describe → try → give it a number → let it work."
      >
        <div className="grid gap-6 lg:grid-cols-[340px_minmax(0,1fr)]">
          <div className="flex flex-col gap-2.5">
            {STEPS.map((s, i) => (
              <button
                key={s.title}
                onClick={() => setStep(i)}
                className={cx(
                  "flex items-start gap-3.5 rounded-2xl p-4 text-left transition-all",
                  i === step
                    ? "border border-[rgba(13,12,11,0.14)] bg-white shadow-[0_6px_18px_rgba(13,12,11,0.07)]"
                    : "border border-[rgba(13,12,11,0.09)] bg-transparent hover:bg-white/50",
                )}
              >
                <span
                  className={cx(
                    "flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-[13px] font-bold",
                    i === step ? "bg-[var(--v-ink)] text-[#f7f6f4]" : "bg-[#e7e3dc] text-[var(--v-muted)]",
                  )}
                >
                  {i + 1}
                </span>
                <span className="min-w-0">
                  <span className="mb-1 block text-base font-bold">{s.title}</span>
                  <span className="block text-[13px] leading-[1.5] text-[var(--v-muted)]">{s.sub}</span>
                </span>
              </button>
            ))}
          </div>

          <div className="min-w-0 rounded-[22px] bg-[var(--v-surface-2)] p-5 sm:p-7">
            {step === 0 && (
              <div className="rounded-2xl border border-[var(--v-line)] bg-white p-6">
                <div className="mb-3 text-sm font-bold">Tell us about your business</div>
                <div className="min-h-[150px] rounded-xl border border-[rgba(13,12,11,0.12)] bg-[var(--v-surface-3)] p-4 text-[15px] leading-[1.65] text-[var(--v-body)]">
                  {BUSINESS_TEXT.slice(0, typedLen)}
                  <span
                    className="ml-0.5 inline-block h-[17px] w-0.5 align-[-3px] bg-[var(--v-ink)]"
                    style={{ animation: "voxa-pulse 1s steps(1) infinite" }}
                  />
                </div>
                <div className="mt-4 flex flex-wrap items-center gap-3">
                  <span className="rounded-full bg-[var(--v-ink)] px-6 py-3 text-sm font-semibold text-[#f7f6f4]">
                    Build my agent
                  </span>
                  <span className="text-[13px] text-[var(--v-muted)]">
                    Plain English is enough — no forms, no scripts to write.
                  </span>
                </div>
              </div>
            )}

            {step === 1 && (
              <div className="rounded-2xl border border-[var(--v-line)] bg-white p-6">
                <div className="mb-1.5 text-sm font-bold">Your agent is ready. Want to hear it?</div>
                <div className="mb-5 text-sm text-[var(--v-muted)]">
                  Enter your number and VOXA will call you in about ten seconds.
                </div>
                <div className="mb-5 flex flex-wrap gap-2.5">
                  <div className="min-w-[220px] flex-1 rounded-full border border-[rgba(13,12,11,0.12)] bg-[var(--v-surface-3)] px-5 py-3 text-[15px] text-[var(--v-body)]">
                    +91 98•••• ••42
                  </div>
                  <span className="whitespace-nowrap rounded-full bg-[var(--v-ink)] px-7 py-3 text-sm font-semibold text-[#f7f6f4]">
                    Call me
                  </span>
                </div>
                <div className="flex items-center gap-3.5 rounded-2xl bg-[var(--v-surface-3)] p-4">
                  <span className="voxa-orb h-10 w-10 shrink-0" style={{ backgroundImage: ORBS.warm }} />
                  <div className="min-w-0">
                    <div className="text-sm font-semibold">
                      &ldquo;Smile Dental Clinic, this is Maya. How can I help you today?&rdquo;
                    </div>
                    <div className="mt-1 text-xs text-[var(--v-dim)]">
                      Sample greeting generated from your description
                    </div>
                  </div>
                </div>
              </div>
            )}

            {step === 2 && (
              <div className="grid gap-4 sm:grid-cols-2">
                <div className="rounded-2xl border border-[var(--v-line)] bg-white p-6">
                  <div className="mb-3.5 text-sm font-bold">Get your business number</div>
                  {NUMBERS.map((n) => (
                    <div
                      key={n.value}
                      className={cx(
                        "mb-2 flex items-center justify-between gap-2.5 rounded-xl px-4 py-3 text-sm",
                        n.chosen
                          ? "border border-[var(--v-ink)] font-semibold"
                          : "border border-[rgba(13,12,11,0.12)] text-[var(--v-muted)]",
                      )}
                    >
                      <span className="tabular-nums">{n.value}</span>
                      <span className="text-xs text-[var(--v-muted)]">{n.city}</span>
                    </div>
                  ))}
                </div>
                <div className="rounded-2xl border border-[var(--v-line)] bg-white p-6">
                  <div className="mb-3.5 text-sm font-bold">Choose how it sounds</div>
                  {CONTROLS.slice(0, 4).map((c) => (
                    <div
                      key={c.title}
                      className="mb-2 flex items-center justify-between gap-2.5 rounded-xl border border-[rgba(13,12,11,0.12)] px-4 py-3 text-sm"
                    >
                      <span className="text-[var(--v-muted)]">{c.title}</span>
                      <span className="font-semibold">{c.value}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {step === 3 && (
              <div className="rounded-2xl border border-[var(--v-line)] bg-white p-6">
                <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
                  <div className="text-sm font-bold">Your AI employee is on duty</div>
                  <div className="inline-flex items-center gap-1.5 text-xs font-semibold text-[oklch(52%_0.14_145)]">
                    <LiveDot />Sample data
                  </div>
                </div>
                <div className="mb-4 grid grid-cols-3 gap-3">
                  {DUTY_STATS.map((d) => (
                    <div key={d.label} className="min-w-0 rounded-xl bg-[var(--v-surface-3)] p-3.5">
                      <div className="text-[11px] text-[var(--v-dim)]">{d.label}</div>
                      <div className="text-xl font-extrabold tracking-[-0.02em]">{d.value}</div>
                    </div>
                  ))}
                </div>
                <div
                  className="flex h-[110px] items-center justify-center rounded-xl px-2 text-center font-mono text-[11px] text-[var(--v-dim)]"
                  style={{
                    background:
                      "repeating-linear-gradient(135deg, #f4f2ee, #f4f2ee 8px, #eceae4 8px, #eceae4 16px)",
                  }}
                >
                  calls answered this week
                </div>
              </div>
            )}
          </div>
        </div>
      </Section>

      {/* ---- training ---------------------------------------------------- */}
      <Section
        title="Teach your AI employee about your business."
        lede="It reads like an onboarding checklist for a new hire — because that's exactly what it is."
      >
        <div className="grid gap-5 rounded-[24px] bg-[var(--v-surface-2)] p-5 sm:p-6 lg:grid-cols-[300px_minmax(0,1fr)]">
          <div className="flex flex-col gap-1.5">
            {TOPICS.map((t, i) => (
              <button
                key={t.title}
                onClick={() => setTopic(i)}
                className={cx(
                  "rounded-[13px] px-4 py-3.5 text-left text-[15px] transition-all",
                  i === topic
                    ? "border border-[rgba(13,12,11,0.12)] bg-white font-bold text-[var(--v-ink)]"
                    : "border border-transparent bg-transparent font-medium text-[var(--v-muted)] hover:text-[var(--v-ink)]",
                )}
              >
                {t.title}
              </button>
            ))}
          </div>

          <div className="min-w-0 rounded-[18px] border border-[var(--v-line)] bg-white p-6 sm:p-7">
            <div className="text-2xl font-bold tracking-[-0.02em]">{activeTopic.title}</div>
            <div className="mt-2 text-[15px] text-[var(--v-muted)]">{activeTopic.prompt}</div>
            <div className="mt-6 rounded-2xl border border-[var(--v-line)] bg-[var(--v-surface-3)] p-5 text-[15px] leading-[1.65] text-[var(--v-body)]">
              {activeTopic.example}
            </div>
            <div className="mt-4 flex flex-wrap gap-2">
              {activeTopic.chips.map((c) => (
                <span
                  key={c}
                  className="rounded-full border border-[rgba(13,12,11,0.12)] bg-[var(--v-surface-3)] px-3.5 py-[7px] text-[13px] font-semibold text-[var(--v-body)]"
                >
                  {c}
                </span>
              ))}
            </div>
            <div className="mt-5 flex items-start gap-3 rounded-xl bg-[#f4f2ee] p-4">
              <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full border-[1.5px] border-[var(--v-dim)] text-xs font-bold text-[var(--v-muted)]">
                ?
              </span>
              <div className="text-sm leading-relaxed text-[var(--v-muted)]">
                <strong className="text-[var(--v-ink)]">What does this mean?</strong>{" "}
                {activeTopic.explain}
              </div>
            </div>
          </div>
        </div>
      </Section>

      {/* ---- CRM --------------------------------------------------------- */}
      <Section
        title="Every call becomes a customer record."
        lede="Your AI doesn't just answer calls. It remembers your customers."
      >
        <div className="grid gap-5 rounded-[24px] bg-[var(--v-surface-2)] p-5 sm:p-6 lg:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)]">
          <div className="overflow-hidden rounded-2xl border border-[var(--v-line)] bg-white">
            <div className="border-b border-[rgba(13,12,11,0.07)] px-5 py-4 text-sm font-bold">
              Today&apos;s callers <span className="font-medium text-[var(--v-dim)]">(sample data)</span>
            </div>
            {CRM_ROWS.map((r, i) => (
              <div
                key={r.name}
                className={cx(
                  "flex items-center justify-between gap-3.5 px-5 py-4",
                  i < CRM_ROWS.length - 1 && "border-b border-[rgba(13,12,11,0.06)]",
                  i === 0 && "bg-[var(--v-surface-3)]",
                )}
              >
                <div className="min-w-0">
                  <div className="truncate text-[15px] font-bold">{r.name}</div>
                  <div className="truncate text-[13px] text-[var(--v-muted)]">{r.want}</div>
                </div>
                <div className="flex shrink-0 items-center gap-3.5">
                  <span
                    className="whitespace-nowrap rounded-full px-3 py-1 text-xs font-bold"
                    style={tag(r.hue)}
                  >
                    {r.status}
                  </span>
                  <span className="whitespace-nowrap text-xs text-[var(--v-dim)]">{r.time}</span>
                </div>
              </div>
            ))}
          </div>

          <div className="min-w-0 rounded-2xl border border-[var(--v-line)] bg-white p-6">
            <div className="mb-5 flex items-center justify-between gap-3">
              <div className="min-w-0">
                <div className="text-xl font-bold tracking-[-0.02em]">Rahul Sharma</div>
                <div className="text-[13px] text-[var(--v-muted)]">+91 98•••• ••17 · 4 min 12 sec</div>
              </div>
              <span
                className="whitespace-nowrap rounded-full px-3 py-1.5 text-xs font-bold"
                style={tag(40)}
              >
                Hot lead
              </span>
            </div>
            <div className="flex flex-col gap-4">
              {RECORD_FIELDS.map((f) => (
                <div key={f.label}>
                  <div className="mb-1 text-[11px] uppercase tracking-[0.07em] text-[var(--v-dim)]">
                    {f.label}
                  </div>
                  <div className="text-[15px] leading-relaxed">{f.value}</div>
                </div>
              ))}
            </div>
            <div className="mt-6 flex flex-wrap gap-2.5">
              <span className="rounded-full bg-[var(--v-ink)] px-5 py-2.5 text-[13px] font-semibold text-[#f7f6f4]">
                Follow up tomorrow
              </span>
              <span className="rounded-full border border-[var(--v-line-strong)] px-5 py-2.5 text-[13px] font-semibold">
                Play recording
              </span>
            </div>
          </div>
        </div>
      </Section>

      {/* ---- monitoring + control --------------------------------------- */}
      <Section
        title="Your AI. Your rules."
        lede="Watch it work in real time, and change anything about it without asking anyone."
      >
        <div className="grid gap-5 lg:grid-cols-2">
          <div className="rounded-[22px] bg-[var(--v-ink)] p-7 text-[#f2f0ec]">
            <div className="mb-5 flex items-center justify-between gap-3">
              <div className="text-lg font-bold">Live calls</div>
              <div className="inline-flex items-center gap-1.5 text-[13px] text-[#b3ada3]">
                <LiveDot colour="oklch(70% 0.16 145)" />Sample data
              </div>
            </div>
            <div className="flex flex-col gap-2.5">
              {LIVE_CALLS.map((c) => (
                <div
                  key={c.caller}
                  className="flex items-center justify-between gap-3.5 rounded-2xl bg-white/[0.06] px-4 py-4"
                >
                  <div className="min-w-0">
                    <div className="truncate text-[15px] font-semibold">{c.caller}</div>
                    <div className="truncate text-xs text-[#b3ada3]">{c.agent}</div>
                  </div>
                  <div className="flex shrink-0 items-center gap-3.5">
                    <span className="text-xs tabular-nums text-[#b3ada3]">{c.duration}</span>
                    <span className="whitespace-nowrap rounded-full bg-white/[0.12] px-3 py-1 text-xs font-semibold">
                      {c.status}
                    </span>
                  </div>
                </div>
              ))}
            </div>
            <div className="mt-5 border-t border-white/[0.12] pt-4 text-sm leading-relaxed text-[#b3ada3]">
              Open any call to read the live transcript, watch the cost as it accrues, or hang up
              from the browser.
            </div>
          </div>

          <div className="rounded-[22px] border border-[var(--v-line)] bg-white p-7">
            <div className="mb-5 text-lg font-bold">Control center</div>
            <div className="grid gap-3.5 sm:grid-cols-2">
              {CONTROLS.map((c) => (
                <div
                  key={c.title}
                  className="min-w-0 rounded-2xl border border-[var(--v-line)] p-4"
                >
                  <div className="mb-1 text-sm font-bold">{c.title}</div>
                  <div className="mb-2.5 text-[13px] leading-[1.5] text-[var(--v-muted)]">{c.help}</div>
                  <div className="inline-block rounded-full bg-[#f4f2ee] px-3 py-1 text-[13px] font-semibold">
                    {c.value}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      </Section>

      {/* ---- use cases --------------------------------------------------- */}
      <Section id="usecases" title="Businesses already answering every call.">
        <div className="grid gap-px overflow-hidden rounded-[22px] border border-[rgba(13,12,11,0.1)] bg-[rgba(13,12,11,0.1)] sm:grid-cols-2 lg:grid-cols-3">
          {USE_CASES.map((u) => (
            <div key={u.title} className="bg-[var(--v-bg)] px-7 py-8">
              <div className="mb-4 h-9 w-9 rounded-full" style={swatch(u.g)} />
              <div className="mb-2 text-[19px] font-bold">{u.title}</div>
              <div className="text-[15px] leading-relaxed text-[var(--v-muted)]">{u.desc}</div>
            </div>
          ))}
        </div>
      </Section>

      {/* ---- pricing ----------------------------------------------------- */}
      <Section
        id="pricing"
        title="An AI employee costs less than you think."
        lede="No developer, no setup fee, no maintenance contract. The beta is free."
      >
        <div className="grid gap-5 lg:grid-cols-2">
          <div className="rounded-[22px] bg-[var(--v-surface-4)] p-8">
            <div className="mb-5 text-[13px] font-bold uppercase tracking-[0.08em] text-[var(--v-dim)]">
              Custom-built agent
            </div>
            <div className="flex flex-col gap-3">
              {TRAD_COSTS.map((c) => (
                <div
                  key={c.label}
                  className="flex justify-between gap-3 border-b border-dashed border-[rgba(13,12,11,0.14)] pb-3 text-[15px] text-[var(--v-muted)]"
                >
                  <span>{c.label}</span>
                  <span className="whitespace-nowrap">{c.value}</span>
                </div>
              ))}
            </div>
            <div className="mt-5 text-[15px] leading-relaxed text-[var(--v-muted)]">
              And a developer on call every time you want to change a greeting.
            </div>
          </div>

          <div className="relative overflow-hidden rounded-[22px] bg-[var(--v-ink)] p-8 text-[#f2f0ec]">
            <div
              className="pointer-events-none absolute -right-[70px] -top-[110px] h-[300px] w-[300px] rounded-full"
              style={{ background: "radial-gradient(circle, oklch(74% 0.13 40 / 0.35), transparent 70%)" }}
            />
            <div className="relative">
              <div className="mb-5 text-[13px] font-bold uppercase tracking-[0.08em] text-[#8d877e]">
                During the beta
              </div>
              <div className="text-[62px] font-extrabold leading-none tracking-[-0.04em]">
                Free
              </div>
              <div className="mb-6 mt-3 text-[15px] text-[#b3ada3]">
                No card needed. Daily limits apply. The planned price afterwards is {RATE} a minute.
              </div>
              <div className="mb-7 flex flex-col gap-2.5">
                {INCLUDED.map((i) => (
                  <div key={i} className="flex items-center gap-2.5 text-[15px]">
                    <span
                      className="h-1.5 w-1.5 shrink-0 rounded-full"
                      style={{ background: "oklch(74% 0.13 40)" }}
                    />
                    {i}
                  </div>
                ))}
              </div>
              <Link
                href={SIGNUP}
                className="block rounded-full bg-[#f2f0ec] py-4 text-center font-bold text-[var(--v-ink)] transition-colors hover:bg-white"
              >
                Create my AI employee →
              </Link>
            </div>
          </div>
        </div>
      </Section>

      {/* ---- trust ------------------------------------------------------- */}
      <Section
        id="trust"
        title="It's answering your phone. It should be safe."
        lede="Everything below runs by default — nothing to configure."
      >
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {TRUST_ITEMS.map((t) => (
            <div key={t.title} className="rounded-[18px] border border-[var(--v-line)] bg-white p-6">
              <div className="mb-4 h-2.5 w-2.5 rounded-full" style={{ background: t.c }} />
              <div className="mb-2 text-[17px] font-bold">{t.title}</div>
              <div className="text-sm leading-relaxed text-[var(--v-muted)]">{t.desc}</div>
            </div>
          ))}
        </div>
      </Section>

      {/* ---- final CTA --------------------------------------------------- */}
      <section className="px-6 pb-[90px] sm:px-10 lg:px-14">
        <div className="relative mx-auto max-w-[1280px] overflow-hidden rounded-[26px] bg-[var(--v-surface-2)] px-6 py-20 text-center sm:px-12">
          <div
            className="pointer-events-none absolute -top-40 left-1/2 h-[480px] w-[480px] -translate-x-1/2 rounded-full blur-[6px]"
            style={{
              background:
                "radial-gradient(circle at 40% 40%, oklch(82% 0.12 40 / 0.5), oklch(74% 0.13 300 / 0.26) 55%, transparent 72%)",
              animation: "voxa-floaty 12s ease-in-out infinite",
            }}
          />
          <h2 className="relative text-balance text-4xl font-bold leading-[1.06] tracking-[-0.035em] sm:text-5xl lg:text-[52px]">
            Your business is ready for its
            <br />
            first AI employee.
          </h2>
          <p className="relative mt-4 text-lg text-[var(--v-body)]">
            Create one. Train it. Give it a phone. Let it work.
          </p>
          <div className="relative mt-8 flex flex-wrap justify-center gap-3">
            <Pill href={SIGNUP} tone="dark">
              Create my AI employee →
            </Pill>
            <Pill href="#demo">See a sample call</Pill>
          </div>
          <div className="relative mt-5 text-sm text-[#8d877e]">No developer required.</div>
        </div>
      </section>

      {/* ---- footer ------------------------------------------------------ */}
      <footer className="border-t border-[rgba(13,12,11,0.1)] px-6 pb-14 pt-12 sm:px-10 lg:px-14">
        <div className="mx-auto flex max-w-[1280px] flex-wrap items-start justify-between gap-7">
          <div>
            <div className="mb-3 flex items-center gap-2.5">
              <Logo size={16} />
              <span className="text-[17px] font-extrabold tracking-[-0.03em]">VOXA AI</span>
            </div>
            <p className="max-w-[250px] text-[13px] leading-relaxed text-[#8d877e]">
              An AI employee for your business. Create it, train it, give it a phone number — no
              developer required.
            </p>
          </div>
          <div className="flex flex-wrap gap-x-7 gap-y-2.5 text-sm text-[var(--v-muted)]">
            {FOOTER_LINKS.map(([label, href]) => (
              <a key={href} href={href} className="hover:text-black">
                {label}
              </a>
            ))}
            <Link href="/sign-in" className="hover:text-black">
              Sign in
            </Link>
          </div>
        </div>
        <div className="mx-auto mt-10 max-w-[1280px] border-t border-[rgba(13,12,11,0.08)] pt-5 text-[13px] text-[var(--v-dim)]">
          © 2026 VOXA AI. All rights reserved.
        </div>
      </footer>
    </div>
  );
}
