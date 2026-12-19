/**
 * Step 2 — Auto-build. The first screen after the gate.
 *
 * Everything before this point was free to consume; this is the first thing a
 * signed-up person sees, and its only job is to hand them a working agent fast
 * enough that they are still interested when it arrives. So it asks the
 * template's questions and nothing else — configuration lives at step 4, and
 * the full editor at /agents/[id] is not something to meet forty seconds in.
 *
 * On the website field, and why it does less than the landing page implies:
 *
 * The landing page promises "give us your website". There is no endpoint behind
 * that yet — nothing in the control plane fetches a URL or extracts business
 * facts from one. What this does instead is honest and still useful: it derives
 * a starting business name from the domain and lets the person correct it.
 *
 * A progress bar reading "reading your website…" over a fetch that never
 * happens would demo better and be a lie, which is the same trade the landing
 * page's sample-recordings placeholder already refused. When the enrichment
 * endpoint lands, it slots in at `enrich()` below and the rest of this page is
 * unchanged.
 *
 * Readiness is checked before handing off. An agent whose chains have no
 * credential connects a call and then sits in silence, and doing that to
 * someone in the first minute of their first visit is worse than telling them
 * plainly — the same rule the launcher and inbound resolution already hold.
 */

"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { ArrowRight, Sparkles, TriangleAlert } from "lucide-react";

import { SignupRefused, isSignupRefusal } from "@/components/auth/SignupRefused";
import { FunnelPage } from "@/components/funnel/Steps";
import { Badge, Button, ButtonLink, Field, Input, Spinner, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import { SessionProvider, useSession } from "@/lib/session";
import type { Agent, AgentTemplate } from "@/lib/types";

/**
 * A business name to start from, taken from the domain.
 *
 * "https://www.smile-dental.co.in/book" → "Smile Dental". Deliberately crude:
 * it is a prefill the person can overwrite, not a fact, and being wrong in an
 * editable field costs nothing.
 */
function businessNameFromUrl(raw: string): string {
  const host = raw
    .trim()
    .replace(/^https?:\/\//i, "")
    .replace(/^www\./i, "")
    .split(/[/?#]/)[0];

  const label = host.split(".")[0] ?? "";
  return label
    .split(/[-_]/)
    .filter(Boolean)
    .map((word) => word[0].toUpperCase() + word.slice(1))
    .join(" ");
}

export default function BuildPage() {
  const router = useRouter();
  const { data: templates, loading, error: loadError, code, reload } = useAsync(() => api.templates.list(), []);

  const [website, setWebsite] = useState("");
  const [answers, setAnswers] = useState<Record<string, string>>({});
  // Once the person edits the name themselves, the domain stops overwriting it.
  const [nameTouched, setNameTouched] = useState(false);
  const [chosenId, setChosenId] = useState<string | null>(null);
  const [building, setBuilding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notReady, setNotReady] = useState<Agent | null>(null);

  const list = templates ?? [];
  // Default to the general template rather than the first one that happens to
  // be registered. A vertical asks vertical questions — a gaming company being
  // asked which dentist to mention is the failure this guards against — so an
  // industry is something you opt into, never something you land on.
  const template: AgentTemplate | null =
    list.find((t) => t.id === chosenId) ??
    list.find((t) => t.industry === "general") ??
    list[0] ??
    null;

  const questions = template?.setup_questions ?? [];
  const missing = questions.filter((q) => q.required && !answers[q.key]?.trim());

  const setAnswer = (key: string, value: string) => {
    if (key === "business_name") setNameTouched(true);
    setAnswers((prev) => ({ ...prev, [key]: value }));
  };

  const onWebsiteChange = (value: string) => {
    setWebsite(value);
    // TODO(enrichment): when a website→facts endpoint exists, call it here and
    // fill every answer it can, leaving each one editable.
    if (!nameTouched) {
      const derived = businessNameFromUrl(value);
      setAnswers((prev) => ({ ...prev, business_name: derived }));
    }
  };

  const build = async () => {
    if (!template) return;
    setBuilding(true);
    setError(null);
    setNotReady(null);
    try {
      const config = await api.templates.build(template.id, answers);
      const agent = await api.agents.create(
        config.name,
        website.trim() ? `Built from ${website.trim()}` : `Built from the ${template.name} template`,
        config,
      );

      // Refuse to walk someone into a demo that cannot speak.
      if (!agent.ready) {
        setNotReady(agent);
        return;
      }
      router.push(`/start/demo?agent=${agent.id}`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not build your agent.");
    } finally {
      setBuilding(false);
    }
  };

  if (loading) {
    return (
      <FunnelPage step="build" title="Building your agent">
        <Spinner className="mx-auto" />
      </FunnelPage>
    );
  }

  if (isSignupRefusal(code)) return <SignupRefused code={code} onRetry={reload} />;

  if (loadError || !template) {
    return (
      <FunnelPage
        step="build"
        title="Nothing to build from"
        lede={loadError ?? "No templates are available. The control plane may not be running."}
      >
        <ButtonLink href="/start">Back to the start</ButtonLink>
      </FunnelPage>
    );
  }

  if (notReady) {
    return (
      <SessionProvider>
        <NotReady agent={notReady} />
      </SessionProvider>
    );
  }

  return (
    <FunnelPage
      step="build"
      title="Tell us about your business"
      lede="Enough to write your agent's script. You can change every word of it afterwards."
    >
      <div className="space-y-6">
        {list.length > 1 && (
          <Field
            label="Starting point"
            hint="General works for any business. Pick an industry only if yours is listed — it comes pre-tuned for that kind of call."
          >
            <div className="flex flex-wrap gap-2">
              {list.map((t) => (
                <button
                  key={t.id}
                  onClick={() => setChosenId(t.id)}
                  title={t.tagline}
                  className={
                    "rounded-lg border px-3 py-2 text-sm transition-colors " +
                    (t.id === template.id
                      ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--text)]"
                      : "border-[var(--border)] bg-[var(--surface-1)] text-[var(--text-muted)] hover:text-[var(--text)]")
                  }
                >
                  {t.name}
                </button>
              ))}
            </div>
          </Field>
        )}

        <Field
          label="Your website"
          hint="Optional. We use it to fill in your business name — we do not read the site yet."
        >
          <Input value={website} onChange={onWebsiteChange} placeholder="aether.gg" />
        </Field>

        {questions.map((question) => (
          <Field
            key={question.key}
            label={question.label}
            hint={question.help}
            required={question.required}
          >
            {/* A paragraph answer typed into a single-line input is the
                clearest way to tell someone we only wanted a few words. */}
            {question.multiline ? (
              <Textarea
                value={answers[question.key] ?? ""}
                onChange={(value) => setAnswer(question.key, value)}
                placeholder={question.placeholder}
                rows={6}
              />
            ) : (
              <Input
                value={answers[question.key] ?? ""}
                onChange={(value) => setAnswer(question.key, value)}
                placeholder={question.placeholder}
              />
            )}
          </Field>
        ))}

        {/* What the CRM will hold, before they have made a single call. This is
            the clearest way to say that the contact records come with the
            agent rather than being a separate thing to set up. */}
        <div className="rounded-xl border border-[var(--border)] bg-[var(--surface-1)] p-5">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-[var(--accent)]" />
            <p className="text-sm font-medium text-[var(--text)]">
              Recorded for every caller
            </p>
          </div>
          <div className="mt-3 flex flex-wrap gap-1.5">
            {template.captures.map((label) => (
              <Badge key={label}>{label}</Badge>
            ))}
          </div>
        </div>

        {error && <p className="text-sm text-[var(--danger)]">{error}</p>}

        <div className="flex items-center justify-between border-t border-[var(--border)] pt-6">
          <p className="text-xs text-[var(--text-dim)]">
            {missing.length
              ? `${missing.length} question${missing.length === 1 ? "" : "s"} left`
              : "Ready to build"}
          </p>
          <Button
            variant="primary"
            loading={building}
            disabled={missing.length > 0}
            onClick={build}
          >
            Build my agent
            <ArrowRight className="ml-1.5 h-4 w-4" />
          </Button>
        </div>
      </div>
    </FunnelPage>
  );
}

/**
 * The agent exists but has no credential for one of its chains, so the demo
 * would connect to silence. Admins see which key is missing; the platform
 * supplies the keys, so there is nothing for anyone else to fix.
 */
function NotReady({ agent }: { agent: Agent }) {
  const { isAdmin, settled } = useSession();

  if (!settled) {
    return (
      <FunnelPage step="build" title="Building your agent">
        <Spinner className="mx-auto" />
      </FunnelPage>
    );
  }

  if (!isAdmin) {
    return (
      <FunnelPage
        step="build"
        title={`${agent.name} is built, but cannot speak yet`}
        lede="It is saved in your workspace. A voice service we run is not connected, so a call would go quiet. This is on our side: you do not need to do anything, and you can try again later."
      >
        <ButtonLink href="/agents" variant="primary">
          See your agent
        </ButtonLink>
      </FunnelPage>
    );
  }

  return (
    <FunnelPage
      step="build"
      title={`${agent.name} is built, but cannot speak yet`}
      lede="It was created and saved. One part of the voice stack has no key configured, so a call would connect and then go quiet."
    >
      <div className="space-y-6">
        <div className="rounded-xl border border-[var(--warn)]/40 bg-[var(--warn-soft)] p-5">
          <div className="flex items-center gap-2">
            <TriangleAlert className="h-4 w-4 text-[var(--warn)]" />
            <p className="text-sm font-medium text-[var(--text)]">Missing credentials</p>
          </div>
          <ul className="mt-3 space-y-1.5">
            {Object.entries(agent.missing_credentials).map(([modality, providers]) => (
              <li key={modality} className="text-sm text-[var(--text-muted)]">
                <span className="uppercase tracking-wide text-[var(--text-dim)]">{modality}</span>
                {" — "}
                {providers.join(", ")}
              </li>
            ))}
          </ul>
        </div>

        <div className="flex items-center gap-3">
          <ButtonLink href="/credentials" variant="primary">Add a key</ButtonLink>
          <ButtonLink href={`/start/demo?agent=${agent.id}`} variant="ghost">
            Continue anyway
            <ArrowRight className="ml-1.5 h-4 w-4" />
          </ButtonLink>
        </div>
      </div>
    </FunnelPage>
  );
}
