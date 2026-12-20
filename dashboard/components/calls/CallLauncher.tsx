"use client";

/**
 * Call launcher.
 *
 * Covers all five launch modes from one component: single, batch, CSV upload,
 * scheduled and retry-failed. CSV is parsed server-side and previewed *before*
 * anything is dialled — an operator should always see which rows were
 * understood, and which were rejected and why, before numbers start ringing.
 */

import { FileUp, PhoneCall, RotateCcw, Users } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";

import { ActivateButton } from "@/components/agents/ActivateButton";
import { UsageToday, WhyBox } from "@/components/calls/Limits";
import { BetaNumberNotice, isForeign } from "@/components/BetaNumberNotice";
import {
  Badge,
  Button,
  Field,
  Input,
  Modal,
  SectionTitle,
  Select,
  Tabs,
  Textarea,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { useTimeZone, zoneLabel } from "@/lib/timezone";
import type { Agent, Why } from "@/lib/types";

type Mode = "single" | "batch" | "csv" | "retry";

interface ParsedCsv {
  filename: string;
  detected_phone_column: string;
  variable_columns: string[];
  contacts: Array<{ phone_number: string; variables: Record<string, string> }>;
  accepted: number;
  rejected: Array<{ row: number; reason: string }>;
}

export function CallLauncher({
  open,
  onClose,
  onLaunched,
  defaultAgentId,
}: {
  open: boolean;
  onClose: () => void;
  onLaunched: () => void;
  defaultAgentId?: string;
}) {
  const toast = useToast();
  const beta = useTranslations("beta");
  const b8 = useTranslations("b8");
  const times = useTranslations("time");
  const zone = useTimeZone();
  const fileRef = useRef<HTMLInputElement>(null);

  const [mode, setMode] = useState<Mode>("single");
  const [agents, setAgents] = useState<Agent[]>([]);
  const [agentId, setAgentId] = useState(defaultAgentId ?? "");
  const [busy, setBusy] = useState(false);
  /** Why the call just asked for is not made (yet). */
  const [why, setWhy] = useState<Why | null>(null);

  const [phone, setPhone] = useState("");
  const [scheduledAt, setScheduledAt] = useState("");
  const [variablesText, setVariablesText] = useState("");
  const [numbersText, setNumbersText] = useState("");
  const [concurrency, setConcurrency] = useState(3);
  const [csv, setCsv] = useState<ParsedCsv | null>(null);

  useEffect(() => {
    if (!open) return;
    api.agents
      .list()
      .then((list) => {
        // One that is off can still call its owner's phone, to be tried.
        const first = list.find((a) => a.is_active) ?? list[0];
        setAgents(list);
        if (!agentId && first) setAgentId(defaultAgentId ?? first.id);
      })
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  /** Parse the `key=value` lines used for per-call variables. */
  const parseVariables = (): Record<string, string> => {
    const out: Record<string, string> = {};
    for (const line of variablesText.split("\n")) {
      const index = line.indexOf("=");
      if (index > 0) out[line.slice(0, index).trim()] = line.slice(index + 1).trim();
    }
    return out;
  };

  const selectedAgent = agents.find((a) => a.id === agentId);

  const launchSingle = async () => {
    if (!agentId || !phone.trim()) {
      toast("Pick an agent and enter a number.", "warn");
      return;
    }
    setBusy(true);
    setWhy(null);
    try {
      const call = await api.calls.create({
        agent_id: agentId,
        phone_number: phone.trim(),
        variables: parseVariables(),
        scheduled_at: scheduledAt ? new Date(scheduledAt).toISOString() : null,
      });
      if (call.why) {
        // It is on record, and its page says the same.
        setWhy(call.why);
        onLaunched();
      } else if (call.status === "failed") {
        toast(call.error ?? "Call could not be placed.", "danger");
      } else {
        toast(scheduledAt ? "Call scheduled." : `Dialing ${call.phone_number}…`, "ok");
        onLaunched();
        onClose();
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : "Launch failed", "danger");
    } finally {
      setBusy(false);
    }
  };

  const launchBatch = async () => {
    const numbers = numbersText
      .split(/[\n,]/)
      .map((n) => n.trim())
      .filter(Boolean);

    if (!agentId || !numbers.length) {
      toast("Pick an agent and add at least one number.", "warn");
      return;
    }

    setBusy(true);
    try {
      const result = await api.calls.batch({
        agent_id: agentId,
        contacts: numbers.map((phone_number) => ({ phone_number, variables: parseVariables() })),
        concurrency,
      });
      toast(
        `Dispatched ${result.dispatched} of ${result.requested}${result.failed ? ` — ${result.failed} failed` : ""}.`,
        result.failed ? "warn" : "ok",
      );
      onLaunched();
      if (!result.failed) onClose();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Batch failed", "danger");
    } finally {
      setBusy(false);
    }
  };

  const uploadCsv = async (file: File) => {
    setBusy(true);
    try {
      setCsv(await api.calls.uploadCsv(file));
    } catch (err) {
      toast(err instanceof Error ? err.message : "Could not read that CSV", "danger");
    } finally {
      setBusy(false);
    }
  };

  const launchCsv = async () => {
    if (!csv || !agentId) return;
    setBusy(true);
    try {
      const result = await api.calls.batch({
        agent_id: agentId,
        contacts: csv.contacts,
        concurrency,
      });
      toast(`Dispatched ${result.dispatched} of ${result.requested} calls.`, "ok");
      onLaunched();
      onClose();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Batch failed", "danger");
    } finally {
      setBusy(false);
    }
  };

  const retryFailed = async () => {
    setBusy(true);
    try {
      const result = await api.calls.retryAllFailed(agentId || undefined);
      toast(
        result.retried ? `Retrying ${result.retried} calls.` : "Nothing eligible to retry.",
        result.retried ? "ok" : "neutral",
      );
      onLaunched();
      if (result.retried) onClose();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Retry failed", "danger");
    } finally {
      setBusy(false);
    }
  };

  const agentSelect = (
    <Field label="Agent" required>
      <Select
        value={agentId}
        onChange={setAgentId}
        options={agents.map((a) => ({
          value: a.id,
          label: `${a.name} · ${a.config?.language?.output_language ?? ""}${a.is_active ? "" : " · off"}`,
        }))}
        placeholder={agents.length ? "Choose an agent" : "No agents"}
      />
    </Field>
  );

  const variablesField = (
    <Field
      label="Variables"
      hint="One per line as key=value. Fills {{placeholders}} in the agent's prompt."
    >
      <Textarea
        rows={3}
        value={variablesText}
        onChange={setVariablesText}
        placeholder={"contact_name=Priya Nair\ncompany=Acme Logistics"}
      />
    </Field>
  );

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Launch calls"
      width="max-w-2xl"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          {mode === "single" && (
            <Button variant="primary" onClick={launchSingle} loading={busy}>
              {scheduledAt ? "Schedule call" : "Start call"}
            </Button>
          )}
          {mode === "batch" && (
            <Button variant="primary" onClick={launchBatch} loading={busy}>
              Dial batch
            </Button>
          )}
          {mode === "csv" && (
            <Button variant="primary" onClick={launchCsv} loading={busy} disabled={!csv?.accepted}>
              Dial {csv?.accepted ?? 0} contacts
            </Button>
          )}
          {mode === "retry" && (
            <Button variant="primary" onClick={retryFailed} loading={busy}>
              Retry failed calls
            </Button>
          )}
        </>
      }
    >
      <div className="space-y-4">
        <Tabs
          active={mode}
          onChange={(id) => setMode(id as Mode)}
          tabs={[
            { id: "single", label: "Single" },
            { id: "batch", label: "Batch" },
            { id: "csv", label: "CSV" },
            { id: "retry", label: "Retry failed" },
          ]}
        />

        <UsageToday refresh={why} />
        {why && mode === "single" && <WhyBox why={why} />}
        {selectedAgent && !selectedAgent.is_active && mode !== "retry" && (
          <div className="flex flex-wrap items-center justify-between gap-3 text-xs text-[var(--warn)]">
            <p>{b8("off.note")}</p>
            <ActivateButton
              agent={selectedAgent}
              onActivated={(next) => setAgents((all) => all.map((a) => (a.id === next.id ? next : a)))}
            />
          </div>
        )}

        {mode !== "retry" && <BetaNumberNotice />}

        {mode === "single" && (
          <div className="space-y-4">
            {agentSelect}
            <Field label="Phone number" required hint="With the country code." error={isForeign(phone) ? beta("numberWarning") : undefined}>
              <Input value={phone} onChange={setPhone} placeholder="+919876543210" />
            </Field>
            <Field
              label="Schedule for later"
              hint={`Leave empty to dial immediately.${zone ? ` ${times("shownIn", { zone: zoneLabel(zone) })}` : ""}`}
            >
              <Input type="datetime-local" value={scheduledAt} onChange={setScheduledAt} />
            </Field>
            {variablesField}
            {selectedAgent && (
              <div className="rounded-lg border bg-[var(--surface-2)] p-3 text-xs">
                <p className="text-[var(--text-muted)]">
                  <span className="text-[var(--text)]">{selectedAgent.name}</span> will speak{" "}
                  {selectedAgent.config?.language?.output_language} using{" "}
                  {selectedAgent.config?.tts?.links?.[0]?.provider ?? "the default"} for voice and{" "}
                  {selectedAgent.config?.llm?.links?.[0]?.provider ?? "the default"} for reasoning.
                </p>
              </div>
            )}
          </div>
        )}

        {mode === "batch" && (
          <div className="space-y-4">
            {agentSelect}
            <Field label="Phone numbers" required hint="One per line, or comma-separated." error={isForeign(numbersText) ? beta("numberWarning") : undefined}>
              <Textarea
                rows={6}
                value={numbersText}
                onChange={setNumbersText}
                placeholder={"+919876543210\n+918012345678"}
              />
            </Field>
            <Field
              label="Concurrent calls"
              hint="How many lines to hold open at once. Keep this under your SIP trunk's channel limit."
            >
              <Input
                type="number"
                value={String(concurrency)}
                onChange={(v) => setConcurrency(Number(v) || 3)}
              />
            </Field>
            {variablesField}
          </div>
        )}

        {mode === "csv" && (
          <div className="space-y-4">
            {agentSelect}

            <input
              ref={fileRef}
              type="file"
              accept=".csv"
              className="hidden"
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) uploadCsv(file);
              }}
            />

            <button
              onClick={() => fileRef.current?.click()}
              className="flex w-full flex-col items-center gap-2 rounded-lg border border-dashed py-8 text-sm text-[var(--text-muted)] transition-colors hover:border-[var(--accent)] hover:text-[var(--text)]"
            >
              <FileUp className="h-6 w-6" />
              {csv ? `${csv.filename} — click to replace` : "Choose a CSV file"}
              <span className="text-xs text-[var(--text-dim)]">
                Needs a phone column. Every other column becomes a prompt variable.
              </span>
            </button>

            {csv && (
              <div className="space-y-3">
                <div className="flex flex-wrap gap-2">
                  <Badge tone="ok">{csv.accepted} contacts</Badge>
                  <Badge>phone column: {csv.detected_phone_column}</Badge>
                  {csv.variable_columns.map((column) => (
                    <Badge key={column} tone="accent">{`{{${column}}}`}</Badge>
                  ))}
                  {csv.rejected.length > 0 && (
                    <Badge tone="warn">{csv.rejected.length} rows skipped</Badge>
                  )}
                </div>

                <div>
                  <SectionTitle>Preview</SectionTitle>
                  <div className="max-h-44 overflow-y-auto rounded-lg border bg-[var(--surface-2)]">
                    {csv.contacts.slice(0, 25).map((contact, i) => (
                      <div
                        key={i}
                        className="flex items-center gap-3 border-b px-3 py-1.5 text-xs last:border-0"
                      >
                        <span className="font-mono">{contact.phone_number}</span>
                        <span className="truncate text-[var(--text-dim)]">
                          {Object.entries(contact.variables)
                            .map(([k, v]) => `${k}=${v}`)
                            .join("  ")}
                        </span>
                      </div>
                    ))}
                    {csv.contacts.length > 25 && (
                      <p className="px-3 py-1.5 text-xs text-[var(--text-dim)]">
                        +{csv.contacts.length - 25} more
                      </p>
                    )}
                  </div>
                </div>

                {csv.rejected.length > 0 && (
                  <div className="rounded-lg border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] p-3 text-xs text-[var(--warn)]">
                    {csv.rejected.slice(0, 5).map((r) => (
                      <p key={r.row}>
                        Row {r.row}: {r.reason}
                      </p>
                    ))}
                    {csv.rejected.length > 5 && <p>+{csv.rejected.length - 5} more</p>}
                  </div>
                )}

                <Field label="Concurrent calls">
                  <Input
                    type="number"
                    value={String(concurrency)}
                    onChange={(v) => setConcurrency(Number(v) || 3)}
                  />
                </Field>
              </div>
            )}
          </div>
        )}

        {mode === "retry" && (
          <div className="space-y-4">
            <p className="text-sm text-[var(--text-muted)] leading-relaxed">
              Re-dials recent calls that failed, went unanswered or hit a busy signal. Completed and
              cancelled calls are never retried.
            </p>
            <Field label="Limit to one agent" hint="Leave empty to retry across all agents.">
              <Select
                value={agentId}
                onChange={setAgentId}
                options={[
                  { value: "", label: "All agents" },
                  ...agents.map((a) => ({ value: a.id, label: a.name })),
                ]}
              />
            </Field>
          </div>
        )}
      </div>
    </Modal>
  );
}

export function LauncherButtons({ onOpen }: { onOpen: (mode?: string) => void }) {
  return (
    <>
      <Button variant="primary" onClick={() => onOpen("single")}>
        <PhoneCall className="h-3.5 w-3.5" /> Launch call
      </Button>
      <Button onClick={() => onOpen("csv")}>
        <Users className="h-3.5 w-3.5" /> Batch / CSV
      </Button>
      <Button onClick={() => onOpen("retry")}>
        <RotateCcw className="h-3.5 w-3.5" /> Retry failed
      </Button>
    </>
  );
}
