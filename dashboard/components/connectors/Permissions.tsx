"use client";

/** What the assistant may do with each connected service, in plain words (§7.3). */

import { useTranslations } from "next-intl";
import { useState } from "react";

import { Badge, ButtonLink, Card, CardHeader, EmptyState, Select, useToast, type Tone } from "@/components/ui";
import { connectors as api, type Connector, type Mode, type Tier, type Tool } from "@/features/p2.api";
import { NAV, isBuilt } from "@/lib/nav";

import { useNames } from "./names";

const TIER_TONE: Record<Tier, Tone> = {
  read: "neutral",
  draft: "neutral",
  write: "info",
  external_send: "warn",
  money: "danger",
};

/** Where the PIN is set, once that page exists. */
const PIN_PAGE = NAV.flatMap((s) => s.items).find((i) => i.id === "assistant" && isBuilt(i));

function who(tool: Tool) {
  if (tool.personal || tool.tier === "money") return "owner";
  return tool.agent_opt_in ? "agent" : "anyone";
}

export function Permissions({ all, reload }: { all: Connector[]; reload: () => void }) {
  const t = useTranslations("p2.permissions");
  const names = useNames();
  const toast = useToast();
  const [saving, setSaving] = useState<string | null>(null);

  const connected = all
    .map((connector) => ({ connector, tools: connector.accounts.flatMap((a) => a.tools) }))
    .filter(({ tools }) => tools.length > 0);

  const save = async (connector: Connector, tool: Tool, mode: Mode) => {
    setSaving(tool.name);
    try {
      await api.setMode(connector.id, tool.name, mode);
      toast(t("saved"), "ok");
      reload();
    } catch (error) {
      toast(error instanceof Error ? error.message : t("notSaved"), "danger");
    } finally {
      setSaving(null);
    }
  };

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader title={t("howTitle")} />
        <dl className="grid gap-4 text-xs leading-relaxed sm:grid-cols-3">
          {(["confirm", "auto", "never"] as const).map((mode) => (
            <div key={mode}>
              <dt className="text-sm font-medium">{t(`modes.${mode}`)}</dt>
              <dd className="mt-1 text-[var(--text-muted)]">{t(`modeHints.${mode}`)}</dd>
            </div>
          ))}
        </dl>
        <div className="mt-4 space-y-2 border-t pt-4 text-xs leading-relaxed text-[var(--text-muted)]">
          <p>{t("pin")}</p>
          <p>{t("money")}</p>
          {PIN_PAGE && (
            <ButtonLink href={PIN_PAGE.href} size="sm">
              {t("setPin")}
            </ButtonLink>
          )}
        </div>
      </Card>

      {connected.length === 0 && (
        <Card>
          <EmptyState title={t("emptyTitle")} description={t("emptyBody")} />
        </Card>
      )}

      {connected.map(({ connector, tools }) => (
        <Card key={connector.id}>
          <CardHeader title={connector.name} />
          <ul className="divide-y">
            {tools.map((tool) => {
              const label = names.tool(tool.name);
              const detail = names.detail(tool);
              return (
                <li
                  key={tool.name}
                  className="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0"
                >
                  <div className="min-w-0 flex-1 basis-60 space-y-1">
                    <p className="flex flex-wrap items-center gap-2 text-sm font-medium">
                      {label} <Badge tone={TIER_TONE[tool.tier]}>{names.text(`tiers.${tool.tier}`, tool.tier)}</Badge>
                    </p>
                    {detail && <p className="break-words text-xs text-[var(--text-muted)]">{detail}</p>}
                    <p className="text-xs leading-relaxed text-[var(--text-dim)]">{t(`who.${who(tool)}`)}</p>
                  </div>
                  <Select
                    className="w-44"
                    label={label}
                    value={tool.mode}
                    disabled={saving !== null}
                    onChange={(mode) => save(connector, tool, mode as Mode)}
                    options={(["confirm", "auto", "never"] as const)
                      .filter((mode) => mode !== "auto" || tool.tier !== "money")
                      .map((mode) => ({ value: mode, label: t(`modes.${mode}`) }))}
                  />
                </li>
              );
            })}
          </ul>
        </Card>
      ))}
    </div>
  );
}
