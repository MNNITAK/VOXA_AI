"use client";

import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { AgentEditor } from "@/components/agents/AgentEditor";
import { PageHeader } from "@/components/layout/Shell";
import { Button, Skeleton, useToast } from "@/components/ui";
import { api } from "@/lib/api";
import type { AgentConfig } from "@/lib/types";

export default function NewAgentPage() {
  const router = useRouter();
  const toast = useToast();
  const [defaults, setDefaults] = useState<AgentConfig | null>(null);
  const [saving, setSaving] = useState(false);

  // Seeded from the backend so the form always reflects the current schema.
  useEffect(() => {
    api.meta
      .defaults()
      .then(setDefaults)
      .catch((err) => toast(err instanceof Error ? err.message : "Failed to load defaults", "danger"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const save = async (name: string, description: string, config: AgentConfig) => {
    setSaving(true);
    try {
      const agent = await api.agents.create(name, description, config);
      toast("Agent created.", "ok");
      router.push(`/agents/${agent.id}`);
    } catch (err) {
      toast(err instanceof Error ? err.message : "Could not create agent", "danger");
      setSaving(false);
    }
  };

  return (
    <>
      <PageHeader
        title="New agent"
        description="Configure how this agent speaks, which languages it handles, and which providers it uses."
        actions={
          <Link href="/agents">
            <Button variant="ghost">
              <ArrowLeft className="h-3.5 w-3.5" /> Back
            </Button>
          </Link>
        }
      />

      {!defaults ? (
        <div className="space-y-4">
          <Skeleton className="h-32" />
          <Skeleton className="h-96" />
        </div>
      ) : (
        <AgentEditor
          initialName=""
          initialDescription=""
          initialConfig={defaults}
          onSave={save}
          saving={saving}
        />
      )}
    </>
  );
}
