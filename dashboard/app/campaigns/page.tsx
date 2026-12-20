"use client";

import { Megaphone, Pause, Play, Plus, Trash2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import { IndianNumberNotice, isForeign } from "@/components/IndianNumberNotice";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Field,
  Input,
  Modal,
  Select,
  Skeleton,
  Textarea,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { relativeTime, titleCase } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import type { Agent } from "@/lib/types";

const STATUS_TONE: Record<string, "ok" | "warn" | "neutral" | "accent"> = {
  running: "ok",
  paused: "warn",
  completed: "neutral",
  draft: "accent",
  scheduled: "accent",
};

export default function CampaignsPage() {
  const t = useTranslations("pages.campaigns");
  const numbersOnly = useTranslations("indianNumbers");
  const toast = useToast();
  const campaigns = useAsync(() => api.campaigns.list(), [], { pollMs: 10_000 });

  const [agents, setAgents] = useState<Agent[]>([]);
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);

  const [name, setName] = useState("");
  const [agentId, setAgentId] = useState("");
  const [numbers, setNumbers] = useState("");
  const [concurrency, setConcurrency] = useState(3);
  const [maxAttempts, setMaxAttempts] = useState(2);
  const [retryDelay, setRetryDelay] = useState(30);

  useEffect(() => {
    api.agents
      .list()
      .then((list) => {
        const active = list.filter((a) => a.is_active);
        setAgents(active);
        if (active.length && !agentId) setAgentId(active[0].id);
      })
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const create = async () => {
    const contacts = numbers
      .split(/[\n,]/)
      .map((n) => n.trim())
      .filter(Boolean)
      .map((phone_number) => ({ phone_number }));

    if (!name.trim() || !agentId || !contacts.length) {
      toast("Name, agent and at least one number are required.", "warn");
      return;
    }

    setBusy(true);
    try {
      await api.campaigns.create({
        name: name.trim(),
        agent_id: agentId,
        contacts,
        concurrency,
        max_attempts: maxAttempts,
        retry_delay_minutes: retryDelay,
      });
      toast("Campaign created as a draft. Start it when you are ready.", "ok");
      setCreating(false);
      setName("");
      setNumbers("");
      campaigns.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Could not create campaign", "danger");
    } finally {
      setBusy(false);
    }
  };

  const act = async (id: string, action: "start" | "pause" | "resume") => {
    try {
      const result =
        action === "start"
          ? await api.campaigns.start(id)
          : action === "pause"
            ? await api.campaigns.pause(id)
            : await api.campaigns.resume(id);
      toast(
        action === "start"
          ? `Dispatched ${(result as { dispatched?: number }).dispatched ?? 0} calls.`
          : `Campaign ${action}d.`,
        "ok",
      );
      campaigns.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Action failed", "danger");
    }
  };

  const remove = async (id: string, campaignName: string) => {
    if (!confirm(`Delete campaign “${campaignName}”?`)) return;
    try {
      await api.campaigns.remove(id);
      toast("Campaign deleted.", "ok");
      campaigns.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Delete failed", "danger");
    }
  };

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <Button variant="primary" onClick={() => setCreating(true)}>
            <Plus className="h-3.5 w-3.5" /> New campaign
          </Button>
        }
      />

      {campaigns.loading && !campaigns.data ? (
        <div className="grid gap-3 md:grid-cols-2">
          {Array.from({ length: 4 }).map((_, i) => (
            <Skeleton key={i} className="h-40" />
          ))}
        </div>
      ) : campaigns.error && !campaigns.data ? (
        <Card>
          <ErrorState message={campaigns.error} onRetry={campaigns.reload} />
        </Card>
      ) : !campaigns.data?.length ? (
        <Card>
          <EmptyState
            icon={<Megaphone className="h-8 w-8" />}
            title="No campaigns yet"
            description="A campaign dials a contact list at a fixed concurrency and automatically retries the numbers that did not connect."
            action={
              <Button variant="primary" onClick={() => setCreating(true)}>
                <Plus className="h-3.5 w-3.5" /> Create a campaign
              </Button>
            }
          />
        </Card>
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {campaigns.data.map((campaign) => {
            const progress = campaign.total_contacts
              ? campaign.completed_contacts / campaign.total_contacts
              : 0;
            const agent = agents.find((a) => a.id === campaign.agent_id);

            return (
              <Card key={campaign.id}>
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <h3 className="truncate text-sm font-semibold">{campaign.name}</h3>
                    <p className="mt-0.5 truncate text-xs text-[var(--text-muted)]">
                      {agent?.name ?? "Agent removed"}
                    </p>
                  </div>
                  <Badge tone={STATUS_TONE[campaign.status] ?? "neutral"}>
                    {titleCase(campaign.status)}
                  </Badge>
                </div>

                <div className="mt-3">
                  <div className="mb-1 flex justify-between text-xs">
                    <span className="text-[var(--text-muted)]">Progress</span>
                    <span className="tabular-nums">
                      {campaign.completed_contacts} / {campaign.total_contacts}
                    </span>
                  </div>
                  <div className="h-1.5 overflow-hidden rounded-full bg-[var(--surface-3)]">
                    <div
                      className="h-full rounded-full bg-[var(--series-1)] transition-all duration-500"
                      style={{ width: `${Math.max(1, progress * 100)}%` }}
                    />
                  </div>
                </div>

                <dl className="mt-3 grid grid-cols-3 gap-2 border-t pt-3 text-xs">
                  <div>
                    <dt className="text-[var(--text-dim)]">Concurrency</dt>
                    <dd className="tabular-nums">{campaign.concurrency}</dd>
                  </div>
                  <div>
                    <dt className="text-[var(--text-dim)]">Attempts</dt>
                    <dd className="tabular-nums">{campaign.max_attempts}</dd>
                  </div>
                  <div>
                    <dt className="text-[var(--text-dim)]">Retry after</dt>
                    <dd className="tabular-nums">{campaign.retry_delay_minutes}m</dd>
                  </div>
                </dl>

                <div className="mt-3 flex gap-1.5 border-t pt-3">
                  {campaign.status === "running" ? (
                    <Button size="sm" className="flex-1" onClick={() => act(campaign.id, "pause")}>
                      <Pause className="h-3 w-3" /> Pause
                    </Button>
                  ) : campaign.status !== "completed" ? (
                    <Button
                      size="sm"
                      variant="primary"
                      className="flex-1"
                      onClick={() => act(campaign.id, "start")}
                    >
                      <Play className="h-3 w-3" /> Dial next batch
                    </Button>
                  ) : (
                    <span className="flex-1 text-center text-xs text-[var(--text-dim)]">
                      Complete
                    </span>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    title="Delete"
                    onClick={() => remove(campaign.id, campaign.name)}
                  >
                    <Trash2 className="h-3 w-3" />
                  </Button>
                </div>

                <p className="mt-2 text-[10px] text-[var(--text-dim)]">
                  created {relativeTime(campaign.created_at)}
                </p>
              </Card>
            );
          })}
        </div>
      )}

      <Modal
        open={creating}
        onClose={() => setCreating(false)}
        title="New campaign"
        footer={
          <>
            <Button variant="ghost" onClick={() => setCreating(false)}>
              Cancel
            </Button>
            <Button variant="primary" onClick={create} loading={busy}>
              Create campaign
            </Button>
          </>
        }
      >
        <div className="space-y-4">
          <IndianNumberNotice />
          <Field label="Campaign name" required>
            <Input value={name} onChange={setName} placeholder="Admissions follow-up, January" />
          </Field>
          <Field label="Agent" required>
            <Select
              value={agentId}
              onChange={setAgentId}
              options={agents.map((a) => ({ value: a.id, label: a.name }))}
              placeholder={agents.length ? "Choose an agent" : "No active agents"}
            />
          </Field>
          <Field
            label="Phone numbers"
            required
            hint="One per line. Invalid and duplicate numbers are reported rather than dialled."
            error={isForeign(numbers) ? numbersOnly("warning") : undefined}
          >
            <Textarea
              rows={6}
              value={numbers}
              onChange={setNumbers}
              placeholder={"+919876543210\n+918012345678"}
            />
          </Field>
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label="Concurrency" hint="Simultaneous calls">
              <Input
                type="number"
                value={String(concurrency)}
                onChange={(v) => setConcurrency(Number(v) || 3)}
              />
            </Field>
            <Field label="Max attempts" hint="Per contact">
              <Input
                type="number"
                value={String(maxAttempts)}
                onChange={(v) => setMaxAttempts(Number(v) || 2)}
              />
            </Field>
            <Field label="Retry delay" hint="Minutes">
              <Input
                type="number"
                value={String(retryDelay)}
                onChange={(v) => setRetryDelay(Number(v) || 30)}
              />
            </Field>
          </div>
        </div>
      </Modal>
    </>
  );
}
