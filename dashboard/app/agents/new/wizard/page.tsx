"use client";

import { ArrowLeft, ArrowRight, Check, Sparkles } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  CardHeader,
  ErrorState,
  Field,
  Input,
  Skeleton,
  Textarea,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import type { AgentTemplate } from "@/lib/types";

/**
 * The ten-minute path: pick what your business does, answer a handful of
 * plain-English questions, and get a working agent. Everything the full editor
 * exposes is still there afterwards - this just refuses to make a business
 * owner meet it first.
 */
export default function WizardPage() {
  const router = useRouter();
  const toast = useToast();
  const { data: templates, loading, error, reload } = useAsync(() => api.templates.list(), []);

  const [chosen, setChosen] = useState<AgentTemplate | null>(null);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [creating, setCreating] = useState(false);

  const missing = (chosen?.setup_questions ?? [])
    .filter((q) => q.required && !answers[q.key]?.trim())
    .map((q) => q.key);

  const create = async () => {
    if (!chosen) return;
    setCreating(true);
    try {
      const config = await api.templates.build(chosen.id, answers);
      const agent = await api.agents.create(
        config.name,
        `Created from the ${chosen.name} template`,
        config,
      );
      toast("Agent created. Point a number at it to go live.", "ok");
      router.push(`/agents/${agent.id}`);
    } catch (err) {
      toast(err instanceof Error ? err.message : "Could not create the agent", "danger");
      setCreating(false);
    }
  };

  if (loading && !templates) return <Skeleton className="h-64" />;
  if (!templates) {
    return (
      <>
        <PageHeader title="Create your agent" />
        <Card>
          <ErrorState message={error ?? ""} onRetry={reload} />
        </Card>
      </>
    );
  }

  // -- step 1: what kind of business ------------------------------------
  if (!chosen) {
    return (
      <>
        <PageHeader
          title="Create your agent"
          description="Choose what your business does. We will set up the rest."
          actions={
            <ButtonLink href="/agents/new">Start from scratch instead</ButtonLink>
          }
        />

        <div className="grid gap-3 md:grid-cols-2">
          {templates.map((template) => (
            <Card key={template.id} className="flex flex-col">
              <div className="flex items-start gap-2">
                <Sparkles className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent)]" />
                <div>
                  <h3 className="text-sm font-semibold">{template.name}</h3>
                  <p className="mt-0.5 text-xs text-[var(--text-muted)]">{template.tagline}</p>
                </div>
              </div>

              <p className="mt-3 text-xs leading-relaxed text-[var(--text-muted)]">
                {template.description}
              </p>

              {/* Showing what it captures up front is the clearest way to
                  explain that the CRM comes with the agent. */}
              <div className="mt-3 border-t pt-3">
                <p className="mb-1.5 text-[11px] uppercase tracking-wide text-[var(--text-dim)]">
                  Records for every caller
                </p>
                <div className="flex flex-wrap gap-1">
                  {template.captures.map((label) => (
                    <Badge key={label}>{label}</Badge>
                  ))}
                </div>
              </div>

              <Button
                variant="primary"
                className="mt-3 w-full"
                onClick={() => setChosen(template)}
              >
                Use this <ArrowRight className="h-3.5 w-3.5" />
              </Button>
            </Card>
          ))}
        </div>
      </>
    );
  }

  // -- step 2: the questions --------------------------------------------
  return (
    <>
      <button
        onClick={() => setChosen(null)}
        className="mb-3 inline-flex items-center gap-1.5 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
      >
        <ArrowLeft className="h-3 w-3" /> Choose a different type
      </button>

      <PageHeader
        title={chosen.name}
        description={`${chosen.setup_questions.length} questions and you are done.`}
      />

      <div className="grid gap-4 lg:grid-cols-[1fr_300px]">
        <Card>
          <div className="space-y-4">
            {chosen.setup_questions.map((question) => (
              <Field key={question.key} label={question.label} hint={question.help}>
                {question.multiline ? (
                  <Textarea
                    value={answers[question.key] ?? ""}
                    onChange={(v) => setAnswers({ ...answers, [question.key]: v })}
                    placeholder={question.placeholder}
                    rows={6}
                  />
                ) : (
                  <Input
                    value={answers[question.key] ?? ""}
                    onChange={(v) => setAnswers({ ...answers, [question.key]: v })}
                    placeholder={question.placeholder}
                  />
                )}
              </Field>
            ))}

            <div className="flex items-center justify-between border-t pt-4">
              <p className="text-xs text-[var(--text-dim)]">
                {missing.length
                  ? `${missing.length} required question${missing.length === 1 ? "" : "s"} left`
                  : "Ready to create"}
              </p>
              <Button
                variant="primary"
                loading={creating}
                disabled={missing.length > 0}
                onClick={create}
              >
                <Check className="h-3.5 w-3.5" /> Create agent
              </Button>
            </div>
          </div>
        </Card>

        <Card>
          <CardHeader title="What happens next" />
          <ol className="space-y-2.5 text-xs text-[var(--text-muted)]">
            <li>
              <strong className="text-[var(--text)]">1. Your agent is created</strong>
              <br />
              With a script written for your industry. You can edit every word.
            </li>
            <li>
              <strong className="text-[var(--text)]">2. Point a number at it</strong>
              <br />
              Go to Numbers and assign the line your customers already call.
            </li>
            <li>
              <strong className="text-[var(--text)]">3. It answers</strong>
              <br />
              Every call becomes a contact, with the details captured for you.
            </li>
          </ol>
        </Card>
      </div>
    </>
  );
}
