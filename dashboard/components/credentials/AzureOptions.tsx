"use client";

/** Endpoint and deployments of the Azure key: what the chain editor offers as Azure's models. */

import { Plus, Trash2 } from "lucide-react";

import { Button, Field, Input } from "@/components/ui";

export interface AzureForm {
  endpoint: string;
  /** Prices as typed, in USD per million tokens; blank is unknown. */
  deployments: { name: string; input: string; output: string }[];
}

type Stored = { name: string; per_1m_input_tokens: number | null; per_1m_output_tokens: number | null };

export function azureForm(settings: Record<string, unknown>): AzureForm {
  const stored = (settings.deployments ?? []) as Stored[];
  const deployments = stored.map((d) => ({
    name: d.name,
    input: d.per_1m_input_tokens?.toString() ?? "",
    output: d.per_1m_output_tokens?.toString() ?? "",
  }));
  return {
    endpoint: (settings.endpoint as string | undefined) ?? "",
    deployments: deployments.length ? deployments : [{ name: "", input: "", output: "" }],
  };
}

export function azureSettings(form: AzureForm): Record<string, unknown> {
  // Something that is no number goes to the API as it is, which says what is wrong.
  const price = (text: string) => (text.trim() ? Number(text) || text : null);
  return {
    endpoint: form.endpoint,
    deployments: form.deployments
      .filter((d) => d.name.trim())
      .map((d) => ({
        name: d.name.trim(),
        per_1m_input_tokens: price(d.input),
        per_1m_output_tokens: price(d.output),
      })),
  };
}

export function AzureOptions({ form, onChange }: { form: AzureForm; onChange: (form: AzureForm) => void }) {
  const set = (index: number, patch: Partial<AzureForm["deployments"][number]>) =>
    onChange({ ...form, deployments: form.deployments.map((d, i) => (i === index ? { ...d, ...patch } : d)) });

  return (
    <>
      <Field
        label="Endpoint"
        required
        hint="As copied from the Azure portal. A project or /responses address is cut down to the resource."
      >
        <Input
          value={form.endpoint}
          onChange={(endpoint) => onChange({ ...form, endpoint })}
          placeholder="https://your-resource.services.ai.azure.com"
        />
      </Field>

      <Field
        label="Deployments"
        required
        hint="The names you gave them in Azure, and their prices in USD per million tokens (input, output). Without a price, $15 and $120 are counted against the budgets."
      >
        <div className="space-y-2">
          {form.deployments.map((deployment, index) => (
            <div key={index} className="grid grid-cols-[1fr_5.5rem_5.5rem_auto] items-center gap-2">
              <Input
                value={deployment.name}
                onChange={(name) => set(index, { name })}
                placeholder="gpt-5.6-luna"
                label="Deployment name"
              />
              <Input
                value={deployment.input}
                onChange={(input) => set(index, { input })}
                placeholder="unknown"
                label="Input price"
              />
              <Input
                value={deployment.output}
                onChange={(output) => set(index, { output })}
                placeholder="unknown"
                label="Output price"
              />
              <Button
                size="sm"
                variant="ghost"
                title="Remove"
                onClick={() => onChange({ ...form, deployments: form.deployments.filter((_, i) => i !== index) })}
              >
                <Trash2 className="h-3 w-3" />
              </Button>
            </div>
          ))}
          <Button
            size="sm"
            variant="ghost"
            onClick={() =>
              onChange({ ...form, deployments: [...form.deployments, { name: "", input: "", output: "" }] })
            }
          >
            <Plus className="h-3 w-3" /> Add deployment
          </Button>
        </div>
      </Field>
    </>
  );
}

export function AzureSummary({ settings }: { settings: Record<string, unknown> }) {
  return (
    <ul className="mt-1.5 space-y-0.5 text-[11px] text-[var(--text-dim)]">
      {azureForm(settings)
        .deployments.filter((d) => d.name)
        .map((d) => (
          <li key={d.name} className="truncate">
            <span className="font-mono">{d.name}</span> · {d.input ? `$${d.input} / $${d.output}` : "price unknown"}
          </li>
        ))}
    </ul>
  );
}
