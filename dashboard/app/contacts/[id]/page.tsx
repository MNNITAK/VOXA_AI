"use client";

import {
  ArrowLeft,
  PhoneIncoming,
  PhoneOff,
  PhoneOutgoing,
  Save,
} from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  EmptyState,
  ErrorState,
  Field,
  Input,
  Select,
  Skeleton,
  Textarea,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { duration, outcomeTone, relativeTime, titleCase } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import type { ContactCall } from "@/lib/types";

const STAGES = ["new", "contacted", "qualified", "booked", "won", "lost", "do_not_call"];

export default function ContactPage() {
  const { id } = useParams<{ id: string }>();
  const toast = useToast();
  const { data, loading, error, reload } = useAsync(() => api.contacts.get(id), [id]);

  const [draft, setDraft] = useState({ name: "", email: "", company: "", stage: "", notes: "" });
  const [saving, setSaving] = useState(false);

  // Fill the form whenever a new copy of the contact arrives.
  const [loaded, setLoaded] = useState(data);
  if (data && data !== loaded) {
    setLoaded(data);
    setDraft({
      name: data.name ?? "",
      email: data.email ?? "",
      company: data.company ?? "",
      stage: data.stage,
      notes: data.notes ?? "",
    });
  }

  const save = async () => {
    setSaving(true);
    try {
      await api.contacts.update(id, draft);
      toast("Saved.", "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Save failed", "danger");
    } finally {
      setSaving(false);
    }
  };

  const toggleDnc = async () => {
    if (!data) return;
    try {
      await api.contacts.update(id, { do_not_call: !data.do_not_call });
      toast(data.do_not_call ? "Calling re-enabled." : "Added to do-not-call.", "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Update failed", "danger");
    }
  };

  if (loading && !data) return <Skeleton className="h-96" />;
  if (!data) {
    return (
      <Card>
        <ErrorState message={error ?? "Contact not found."} onRetry={reload} />
      </Card>
    );
  }

  // Labels come from the capture schema of whichever agents called this
  // person, so the CRM shows "Reason for visit" rather than reason_for_visit.
  const labels = new Map(data.field_schema.map((f) => [f.name, f.label]));
  const captured = Object.entries(data.fields ?? {}).filter(
    ([, value]) => value !== null && value !== "",
  );

  return (
    <>
      <Link
        href="/contacts"
        className="mb-3 inline-flex items-center gap-1.5 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
      >
        <ArrowLeft className="h-3 w-3" /> All contacts
      </Link>

      <PageHeader
        title={data.name || data.phone_number}
        description={
          data.call_count === 1
            ? "First contact — one call so far."
            : `${data.call_count} calls, first seen ${relativeTime(data.first_seen_at)}.`
        }
        actions={
          <Button variant={data.do_not_call ? "ghost" : "danger"} onClick={toggleDnc}>
            <PhoneOff className="h-3.5 w-3.5" />
            {data.do_not_call ? "Allow calls" : "Do not call"}
          </Button>
        }
      />

      {data.do_not_call && (
        <Card className="mb-4 border-[rgba(248,113,113,0.3)] bg-[var(--danger-soft)]">
          <p className="text-xs text-[var(--danger)]">
            This contact is suppressed. Outbound calls to {data.phone_number} are refused before
            they are dialled.
          </p>
        </Card>
      )}

      {data.next_action && (
        <Card className="mb-4 border-[rgba(201,133,0,0.35)]">
          <CardHeader title="Next action" subtitle="Suggested by the last call" />
          <p className="text-sm">{data.next_action}</p>
        </Card>
      )}

      <div className="grid gap-4 lg:grid-cols-[1fr_320px]">
        {/* ---- timeline: the reason this page exists -------------------- */}
        <Card className="p-0">
          <div className="px-4 pt-4">
            <CardHeader
              title="Call history"
              subtitle="Every conversation with this person, newest first"
            />
          </div>

          {!data.calls.length ? (
            <div className="px-4 pb-4">
              <EmptyState
                icon={<PhoneIncoming className="h-8 w-8" />}
                title="No calls yet"
                description="This contact was created but has not spoken to an agent."
              />
            </div>
          ) : (
            <ol className="divide-y">
              {data.calls.map((call) => (
                <TimelineEntry key={call.id} call={call} labels={labels} />
              ))}
            </ol>
          )}
        </Card>

        {/* ---- details -------------------------------------------------- */}
        <div className="space-y-4">
          <Card>
            <CardHeader title="Details" />
            <div className="space-y-3">
              <Field label="Name">
                <Input
                  value={draft.name}
                  onChange={(v) => setDraft({ ...draft, name: v })}
                  placeholder="Not captured yet"
                />
              </Field>
              <Field label="Phone">
                <Input value={data.phone_number} onChange={() => {}} disabled />
              </Field>
              <Field label="Email">
                <Input
                  value={draft.email}
                  onChange={(v) => setDraft({ ...draft, email: v })}
                  placeholder="Not captured yet"
                />
              </Field>
              <Field label="Company">
                <Input
                  value={draft.company}
                  onChange={(v) => setDraft({ ...draft, company: v })}
                />
              </Field>
              <Field label="Stage">
                <Select
                  value={draft.stage}
                  onChange={(v) => setDraft({ ...draft, stage: v })}
                  options={STAGES.map((s) => ({ value: s, label: titleCase(s) }))}
                />
              </Field>
              <Field label="Notes">
                <Textarea
                  rows={4}
                  value={draft.notes}
                  onChange={(v) => setDraft({ ...draft, notes: v })}
                  placeholder="Anything the agent would not have captured."
                />
              </Field>
              <Button variant="primary" className="w-full" loading={saving} onClick={save}>
                <Save className="h-3.5 w-3.5" /> Save
              </Button>
            </div>
          </Card>

          <Card>
            <CardHeader
              title="Captured on calls"
              subtitle="Filled in automatically by your agent"
            />
            {!captured.length ? (
              <p className="text-xs text-[var(--text-dim)]">
                Nothing captured yet. What gets captured is set by the agent&rsquo;s fields.
              </p>
            ) : (
              <dl className="space-y-2 text-xs">
                {captured.map(([key, value]) => (
                  <div key={key} className="flex justify-between gap-3">
                    <dt className="text-[var(--text-dim)]">{labels.get(key) ?? titleCase(key)}</dt>
                    <dd className="text-right font-medium">{renderValue(value)}</dd>
                  </div>
                ))}
              </dl>
            )}
          </Card>
        </div>
      </div>
    </>
  );
}

function TimelineEntry({
  call,
  labels,
}: {
  call: ContactCall;
  labels: Map<string, string>;
}) {
  const inbound = call.direction === "inbound";
  const Icon = inbound ? PhoneIncoming : PhoneOutgoing;
  const facts = Object.entries(call.extracted ?? {}).filter(
    ([key, value]) => key !== "follow_up" && value !== null && value !== "",
  );

  return (
    <li className="px-4 py-3">
      <div className="flex items-start gap-3">
        <Icon
          className={`mt-0.5 h-4 w-4 shrink-0 ${inbound ? "text-[var(--ok)]" : "text-[var(--text-dim)]"}`}
        />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-medium">{inbound ? "Called in" : "We called"}</span>
            <span className="text-xs text-[var(--text-dim)]">
              {call.started_at ? relativeTime(call.started_at) : "—"}
            </span>
            {call.duration_s > 0 && (
              <span className="text-xs text-[var(--text-dim)]">
                {duration(call.duration_s)}
              </span>
            )}
            {call.outcome && call.outcome !== "unknown" && (
              <Badge tone={outcomeTone(call.outcome)}>{titleCase(call.outcome)}</Badge>
            )}
          </div>

          {call.summary ? (
            <p className="mt-1 text-sm leading-relaxed text-[var(--text-muted)]">{call.summary}</p>
          ) : (
            <p className="mt-1 text-xs italic text-[var(--text-dim)]">No summary for this call.</p>
          )}

          {facts.length > 0 && (
            <div className="mt-2 flex flex-wrap gap-1.5">
              {facts.map(([key, value]) => (
                <span
                  key={key}
                  className="rounded border border-[var(--border)] bg-[var(--surface-2)] px-1.5 py-0.5 text-[11px]"
                >
                  <span className="text-[var(--text-dim)]">{labels.get(key) ?? titleCase(key)}: </span>
                  {renderValue(value)}
                </span>
              ))}
            </div>
          )}

          <Link
            href={`/calls/${call.id}`}
            className="mt-1.5 inline-block text-[11px] text-[var(--accent)] hover:underline"
          >
            Read the transcript
          </Link>
        </div>
      </div>
    </li>
  );
}

function renderValue(value: unknown): string {
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (value === null || value === undefined) return "—";
  return String(value);
}
