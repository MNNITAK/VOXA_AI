"use client";

import { ArrowLeft, Mic, PhoneCall, Power } from "lucide-react";
import { useParams, useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import { AgentEditor } from "@/components/agents/AgentEditor";
import { AgentCalls } from "@/components/agents/WhoAnswers";
import { UsageToday } from "@/components/calls/Limits";
import { PageHeader } from "@/components/layout/Shell";
import { Badge, Button, ButtonLink, Card, Skeleton, useToast } from "@/components/ui";
import { api } from "@/lib/api";
import { useSession } from "@/lib/session";
import type { Agent, AgentConfig } from "@/lib/types";

export default function EditAgentPage() {
  const t = useTranslations("b8");
  const { me } = useSession();
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const toast = useToast();

  const [agent, setAgent] = useState<Agent | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.agents
      .get(params.id)
      .then(setAgent)
      .catch((err) => setError(err instanceof Error ? err.message : "Not found"));
  }, [params.id]);

  const save = async (name: string, description: string, config: AgentConfig) => {
    setSaving(true);
    try {
      const updated = await api.agents.update(params.id, { name, description, config });
      setAgent(updated);
      toast("Saved. New calls use this configuration immediately.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : "Save failed", "danger");
    } finally {
      setSaving(false);
    }
  };

  const toggleActive = async () => {
    if (!agent) return;
    if (agent.is_active && agent.id === me?.personal_agent_id && !confirm(t("assistant.deactivate"))) return;
    try {
      const updated = await api.agents.update(agent.id, { is_active: !agent.is_active });
      setAgent(updated);
      toast(updated.is_active ? "Agent activated." : "Agent deactivated.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : "Update failed", "danger");
    }
  };

  if (error) {
    return (
      <Card>
        <p className="text-sm text-[var(--danger)]">{error}</p>
        <Button className="mt-3" onClick={() => router.push("/agents")}>
          Back to agents
        </Button>
      </Card>
    );
  }

  if (!agent) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-16" />
        <Skeleton className="h-32" />
        <Skeleton className="h-96" />
      </div>
    );
  }

  return (
    <>
      <PageHeader
        title={agent.name}
        description={agent.description || "Configure this agent's behaviour, languages and providers."}
        actions={
          <>
            <Badge tone={agent.is_active ? "ok" : "warn"}>
              {agent.is_active ? "active" : "inactive"}
            </Badge>
            <ButtonLink href={`/try/${agent.id}`}>
              <Mic className="h-3.5 w-3.5" /> Talk in browser
            </ButtonLink>
            <ButtonLink href={`/calls?launch=1&agent=${agent.id}`} variant="primary">
              <PhoneCall className="h-3.5 w-3.5" /> Call a phone
            </ButtonLink>
            <Button onClick={toggleActive}>
              <Power className="h-3.5 w-3.5" /> {agent.is_active ? "Deactivate" : "Activate"}
            </Button>
            <ButtonLink href="/agents" variant="ghost">
              <ArrowLeft className="h-3.5 w-3.5" /> Back
            </ButtonLink>
          </>
        }
      />

      {!agent.is_active && <p className="mb-4 text-sm text-[var(--warn)]">{t("off.note")}</p>}
      <UsageToday className="mb-4" />
      <AgentCalls agentId={agent.id} />

      <AgentEditor
        key={agent.version}
        initialName={agent.name}
        initialDescription={agent.description}
        initialConfig={agent.config}
        onSave={save}
        saving={saving}
      />
    </>
  );
}
