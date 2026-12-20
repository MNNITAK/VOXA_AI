"use client";

/**
 * Failover-ladder editor.
 *
 * Renders a provider chain as an explicit primary → fallback → fallback stack,
 * because that vertical shape is the mental model operators already have. The
 * "Test chain" action runs every link against its real API and reports latency
 * per link, so a fallback can be proven *before* a live call depends on it. It
 * spends platform credit, so the API allows it for admins only.
 */

import { AlertTriangle, ArrowDown, Check, FlaskConical, Plus, Sparkles, Trash2, X } from "lucide-react";
import { useState } from "react";

import { Badge, Button, Field, Input, Select, Spinner, cx, useToast } from "@/components/ui";
import { api } from "@/lib/api";
import { useSession } from "@/lib/session";
import type { ChainTestResult, ProviderChain, ProviderInfo } from "@/lib/types";

/** How long to wait before the next link. The caller hears this as silence. As in `core/config/schemas.py`. */
const DEFAULT_TIMEOUT_MS = { stt: 6_000, tts: 6_000, llm: 3_500 } as const;

const ROLE_LABEL = (index: number) => (index === 0 ? "Primary" : `Fallback ${index}`);

export function ChainEditor({
  modality,
  chain,
  providers,
  onChange,
  language,
  recommended,
}: {
  modality: "stt" | "tts" | "llm";
  chain: ProviderChain;
  providers: ProviderInfo[];
  onChange: (chain: ProviderChain) => void;
  language?: string;
  recommended?: string[];
}) {
  const toast = useToast();
  const { isAdmin } = useSession();
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<ChainTestResult | null>(null);

  const options = providers
    .filter((p) => p.modality === modality)
    .map((p) => ({ value: p.id, label: p.name }));

  const update = (index: number, patch: Partial<ProviderChain["links"][number]>) => {
    const links = chain.links.map((link, i) => (i === index ? { ...link, ...patch } : link));
    onChange({ ...chain, links });
  };

  const addLink = () => {
    const unused = options.find((o) => !chain.links.some((l) => l.provider === o.value));
    onChange({
      ...chain,
      links: [
        ...chain.links,
        {
          provider: unused?.value ?? options[0]?.value ?? "",
          model: null,
          timeout_ms: DEFAULT_TIMEOUT_MS[modality],
          max_retries: 1,
          options: {},
          enabled: true,
        },
      ],
    });
  };

  const removeLink = (index: number) => {
    if (chain.links.length <= 1) {
      toast("A chain needs at least one provider.", "warn");
      return;
    }
    onChange({ ...chain, links: chain.links.filter((_, i) => i !== index) });
  };

  const move = (index: number, direction: -1 | 1) => {
    const target = index + direction;
    if (target < 0 || target >= chain.links.length) return;
    const links = [...chain.links];
    [links[index], links[target]] = [links[target], links[index]];
    onChange({ ...chain, links });
  };

  const applyRecommended = () => {
    if (!recommended?.length) return;
    onChange({
      ...chain,
      links: recommended.map((provider, i) => ({
        provider,
        model: null,
        timeout_ms: DEFAULT_TIMEOUT_MS[modality],
        max_retries: 1,
        options: {},
        enabled: true,
        ...(chain.links[i]?.provider === provider ? { model: chain.links[i].model } : {}),
      })),
    });
    toast(`Applied the recommended ${modality.toUpperCase()} stack for this language.`, "ok");
  };

  const runTest = async () => {
    setTesting(true);
    setResult(null);
    try {
      const outcome = await api.providers.testChain(modality, chain, undefined, language);
      setResult(outcome);
      if (outcome.healthy_links === 0) {
        toast("No provider in this chain is working. Check credentials.", "danger");
      } else if (!outcome.resilient) {
        toast("Chain works, but has no proven fallback.", "warn");
      } else {
        toast(`Chain healthy — ${outcome.healthy_links} of ${outcome.total_links} links working.`, "ok");
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : "Test failed", "danger");
    } finally {
      setTesting(false);
    }
  };

  const resultFor = (index: number) => result?.results.find((r) => r.rank === index);

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-[var(--text-muted)]">
          Tried top to bottom. If a provider errors, times out or its circuit breaker is open, the
          next one takes over mid-call.
        </p>
        <div className="flex gap-1.5">
          {recommended && recommended.length > 0 && (
            <Button size="sm" variant="ghost" onClick={applyRecommended}>
              <Sparkles className="h-3 w-3" /> Use recommended
            </Button>
          )}
          {isAdmin && (
            <Button size="sm" onClick={runTest} loading={testing}>
              <FlaskConical className="h-3 w-3" /> Test chain
            </Button>
          )}
        </div>
      </div>

      {result && (
        <div
          className={cx(
            "rounded-lg border px-3 py-2 text-xs",
            result.healthy_links === 0
              ? "border-[rgba(248,113,113,0.3)] bg-[var(--danger-soft)] text-[var(--danger)]"
              : result.resilient
                ? "border-[rgba(52,211,153,0.3)] bg-[var(--ok-soft)] text-[var(--ok)]"
                : "border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] text-[var(--warn)]",
          )}
        >
          {result.healthy_links === 0
            ? "No working provider — this agent cannot run."
            : result.resilient
              ? `Resilient: ${result.healthy_links} working links, serving from ${result.effective_primary}.`
              : `Only ${result.healthy_links} working link. A single outage would drop calls.`}
        </div>
      )}

      <div className="space-y-2">
        {chain.links.map((link, index) => {
          const provider = providers.find((p) => p.id === link.provider);
          const test = resultFor(index);

          return (
            <div key={index}>
              {index > 0 && (
                <div className="flex justify-center py-0.5">
                  <ArrowDown className="h-3 w-3 text-[var(--text-dim)]" />
                </div>
              )}

              <div
                className={cx(
                  "rounded-lg border bg-[var(--surface-2)] p-3 transition-colors",
                  index === 0 && "border-[var(--border-strong)]",
                  !link.enabled && "opacity-50",
                  test?.ok === false && "border-[rgba(248,113,113,0.35)]",
                  test?.ok === true && "border-[rgba(52,211,153,0.35)]",
                )}
              >
                <div className="mb-2.5 flex items-center gap-2">
                  <Badge tone={index === 0 ? "accent" : "neutral"}>{ROLE_LABEL(index)}</Badge>

                  {test?.ok === true && (
                    <Badge tone="ok">
                      <Check className="h-3 w-3" /> {Math.round(test.latency_ms ?? 0)}ms
                    </Badge>
                  )}
                  {test?.ok === false && (
                    <Badge tone="danger" className="max-w-[16rem] truncate" >
                      <X className="h-3 w-3" /> {test.error}
                    </Badge>
                  )}
                  {provider?.supports_realtime && modality === "stt" && (
                    <Badge tone="info">realtime</Badge>
                  )}
                  {modality === "stt" && provider && !provider.supports_realtime && (
                    <Badge tone="warn" className="gap-1">
                      <AlertTriangle className="h-3 w-3" /> buffered
                    </Badge>
                  )}

                  <div className="ml-auto flex items-center gap-0.5">
                    <button
                      onClick={() => move(index, -1)}
                      disabled={index === 0}
                      title="Move up"
                      className="rounded p-1 text-[var(--text-dim)] hover:bg-[var(--surface-3)] hover:text-[var(--text)] disabled:opacity-30"
                    >
                      ↑
                    </button>
                    <button
                      onClick={() => move(index, 1)}
                      disabled={index === chain.links.length - 1}
                      title="Move down"
                      className="rounded p-1 text-[var(--text-dim)] hover:bg-[var(--surface-3)] hover:text-[var(--text)] disabled:opacity-30"
                    >
                      ↓
                    </button>
                    <button
                      onClick={() => update(index, { enabled: !link.enabled })}
                      title={link.enabled ? "Disable" : "Enable"}
                      className="rounded px-1.5 py-1 text-[10px] text-[var(--text-dim)] hover:bg-[var(--surface-3)] hover:text-[var(--text)]"
                    >
                      {link.enabled ? "on" : "off"}
                    </button>
                    <button
                      onClick={() => removeLink(index)}
                      title="Remove"
                      className="rounded p-1 text-[var(--text-dim)] hover:bg-[var(--danger-soft)] hover:text-[var(--danger)]"
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                </div>

                <div className="grid gap-2 sm:grid-cols-[1.1fr_1.4fr_0.7fr]">
                  <Select
                    value={link.provider}
                    onChange={(value) => update(index, { provider: value, model: null })}
                    options={options}
                  />
                  <Select
                    value={link.model ?? ""}
                    onChange={(value) => update(index, { model: value || null })}
                    options={[
                      { value: "", label: "Provider default" },
                      ...(provider?.models ?? []).map((m) => ({ value: m, label: m })),
                    ]}
                  />
                  <Input
                    value={String(link.timeout_ms)}
                    onChange={(value) => update(index, { timeout_ms: Number(value) || DEFAULT_TIMEOUT_MS[modality] })}
                    type="number"
                  />
                </div>
                <p className="mt-1.5 text-[10px] text-[var(--text-dim)]">
                  Timeout in ms — exceeding it counts as a failure and advances the chain.
                </p>
              </div>
            </div>
          );
        })}
      </div>

      <div className="flex items-center justify-between">
        <Button size="sm" variant="ghost" onClick={addLink}>
          <Plus className="h-3 w-3" /> Add fallback
        </Button>
        {testing && <Spinner />}
      </div>

      <div className="grid gap-3 rounded-lg border bg-[var(--surface-2)] p-3 sm:grid-cols-3">
        <Field label="Breaker threshold" hint="Consecutive failures before benching">
          <Input
            type="number"
            value={String(chain.breaker_threshold)}
            onChange={(v) => onChange({ ...chain, breaker_threshold: Number(v) || 3 })}
          />
        </Field>
        <Field label="Cooldown (s)" hint="How long a failed provider stays benched">
          <Input
            type="number"
            value={String(chain.breaker_cooldown_s)}
            onChange={(v) => onChange({ ...chain, breaker_cooldown_s: Number(v) || 30 })}
          />
        </Field>
        <Field label="Sticky failover" hint="Keep using the fallback for the rest of the call">
          <Select
            value={chain.sticky_failover ? "yes" : "no"}
            onChange={(v) => onChange({ ...chain, sticky_failover: v === "yes" })}
            options={[
              { value: "yes", label: "Stay on fallback" },
              { value: "no", label: "Retry primary each turn" },
            ]}
          />
        </Field>
      </div>
    </div>
  );
}
