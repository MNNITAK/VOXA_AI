"use client";

import { Power } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { Button, useToast } from "@/components/ui";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";

/** Switches an agent on, where it being off is in the way. */
export function ActivateButton({ agent, onActivated }: { agent: Agent; onActivated: (agent: Agent) => void }) {
  const t = useTranslations("b8");
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const activate = async () => {
    setBusy(true);
    try {
      onActivated(await api.agents.update(agent.id, { is_active: true }));
      toast(t("off.activated"), "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : t("failed"), "danger");
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button variant="primary" size="sm" loading={busy} onClick={() => void activate()}>
      <Power className="h-3 w-3" /> {t("off.activate")}
    </Button>
  );
}
