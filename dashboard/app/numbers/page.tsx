"use client";

import { Hash, Plus, Trash2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { IndianNumberNotice } from "@/components/IndianNumberNotice";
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
  Modal,
  Select,
  Skeleton,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import { useSession } from "@/lib/session";

export default function NumbersPage() {
  const t = useTranslations("pages.numbers");
  const toast = useToast();
  const { data: numbers, loading, error, reload } = useAsync(() => api.numbers.list(), []);
  const { data: agents } = useAsync(() => api.agents.list(), []);
  const { isAdmin } = useSession();
  const { data: status } = useAsync(
    async () => (isAdmin ? api.numbers.inboundStatus() : null),
    [isAdmin],
  );

  const [adding, setAdding] = useState(false);
  const [draft, setDraft] = useState({ e164: "", label: "", agent_id: "" });
  const [busy, setBusy] = useState(false);

  const agentName = (id: string | null) =>
    agents?.find((a) => a.id === id)?.name ?? null;

  const add = async () => {
    setBusy(true);
    try {
      await api.numbers.add({
        e164: draft.e164,
        label: draft.label,
        agent_id: draft.agent_id || null,
      });
      toast("Number added.", "ok");
      setAdding(false);
      setDraft({ e164: "", label: "", agent_id: "" });
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Could not add number", "danger");
    } finally {
      setBusy(false);
    }
  };

  const assign = async (id: string, agent_id: string) => {
    try {
      await api.numbers.update(id, { agent_id: agent_id || null });
      toast(agent_id ? "Agent assigned." : "Agent cleared.", "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Update failed", "danger");
    }
  };

  const remove = async (id: string, e164: string) => {
    if (!confirm(`Remove ${e164}? Inbound calls to it will stop being answered.`)) return;
    try {
      await api.numbers.remove(id);
      toast("Number removed.", "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Could not remove the number", "danger");
    }
  };

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          isAdmin && (
            <Button variant="primary" onClick={() => setAdding(true)}>
              <Plus className="h-3.5 w-3.5" /> Add number
            </Button>
          )
        }
      />

      {/* A number assigned to an agent still will not ring without a trunk and
          a dispatch rule at LiveKit, and that failure looks like silence on the
          line - so it is surfaced here rather than left to the logs. */}
      {status && !status.configured && (
        <Card className="mb-4 border-[rgba(201,133,0,0.35)]">
          <CardHeader
            title="Inbound is not provisioned"
            subtitle="Numbers below will not ring until this is set up"
          />
          <p className="text-xs text-[var(--text-muted)]">
            {status.problem ?? "No inbound trunk found."} Run:{" "}
            <code className="rounded bg-[var(--surface-2)] px-1 py-0.5">
              python -m scripts.sip_trunk inbound --numbers +918012345678
            </code>
          </p>
        </Card>
      )}

      {status?.configured && !status.rules?.length && (
        <Card className="mb-4 border-[rgba(201,133,0,0.35)]">
          <CardHeader title="No dispatch rule" subtitle="Calls will connect, then drop" />
          <p className="text-xs text-[var(--text-muted)]">
            You have an inbound trunk but no dispatch rule, so nobody joins the call. The caller
            hears one ring and then silence.
          </p>
        </Card>
      )}

      {loading ? (
        <Skeleton className="h-40" />
      ) : error && !numbers ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !numbers?.length ? (
        <Card>
          <EmptyState
            icon={<Hash className="h-8 w-8" />}
            title="No numbers yet"
            description={
              isAdmin
                ? "Add the number your customers already call, then point it at an agent."
                : "We add numbers for you. Yours will show up here."
            }
            action={
              isAdmin && (
                <Button variant="primary" onClick={() => setAdding(true)}>
                  <Plus className="h-3.5 w-3.5" /> Add number
                </Button>
              )
            }
          />
        </Card>
      ) : (
        <div className="space-y-2">
          {numbers.map((number) => (
            <Card key={number.id}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-sm font-semibold">{number.e164}</span>
                    {!number.agent_id && <Badge tone="danger">no agent</Badge>}
                    {!number.inbound_enabled && <Badge tone="warn">inbound off</Badge>}
                    {number.outbound_caller_id && <Badge tone="info">caller ID</Badge>}
                  </div>
                  {number.label && (
                    <p className="mt-0.5 text-xs text-[var(--text-muted)]">{number.label}</p>
                  )}
                  {!number.agent_id && (
                    <p className="mt-1 text-[11px] text-[var(--danger)]">
                      Calls to this number are refused. Assign an agent to answer them.
                    </p>
                  )}
                </div>

                <div className="flex items-center gap-2">
                  <Select
                    label={`Agent for ${number.e164}`}
                    value={number.agent_id ?? ""}
                    onChange={(v) => assign(number.id, v)}
                    placeholder="Nobody answers"
                    options={(agents ?? [])
                      .filter((a) => a.is_active)
                      .map((a) => ({ value: a.id, label: a.name }))}
                  />
                  {isAdmin && (
                    <Button
                      size="sm"
                      variant="ghost"
                      title="Remove"
                      onClick={() => remove(number.id, number.e164)}
                    >
                      <Trash2 className="h-3 w-3" />
                    </Button>
                  )}
                </div>
              </div>

              {number.agent_id && agentName(number.agent_id) && (
                <p className="mt-2 border-t pt-2 text-xs text-[var(--text-muted)]">
                  Answered by <strong>{agentName(number.agent_id)}</strong>
                </p>
              )}
            </Card>
          ))}
        </div>
      )}

      <Modal open={adding} onClose={() => setAdding(false)} title="Add a phone number">
        <div className="space-y-3">
          <IndianNumberNotice />
          <Field
            label="Number"
            hint="Include the country code, e.g. +918012345678"
          >
            <Input
              value={draft.e164}
              onChange={(v) => setDraft({ ...draft, e164: v })}
              placeholder="+918012345678"
            />
          </Field>
          <Field label="Label" hint="Only for your reference">
            <Input
              value={draft.label}
              onChange={(v) => setDraft({ ...draft, label: v })}
              placeholder="Main line"
            />
          </Field>
          <Field label="Answered by">
            <Select
              value={draft.agent_id}
              onChange={(v) => setDraft({ ...draft, agent_id: v })}
              placeholder="Choose an agent"
              options={(agents ?? [])
                .filter((a) => a.is_active)
                .map((a) => ({ value: a.id, label: a.name }))}
            />
          </Field>
          <div className="flex justify-end gap-2 pt-1">
            <Button onClick={() => setAdding(false)}>Cancel</Button>
            <Button variant="primary" loading={busy} disabled={!draft.e164} onClick={add}>
              Add number
            </Button>
          </div>
        </div>
      </Modal>
    </>
  );
}
