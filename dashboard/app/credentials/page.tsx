"use client";

/**
 * Credential vault.
 *
 * Secrets travel one way only: in. There is deliberately no "reveal" action —
 * the API returns a masked hint and nothing else, so a compromised dashboard
 * session cannot exfiltrate provider keys. Losing a key means rotating it at
 * the provider, which is the correct operational answer regardless.
 */

import { CheckCircle2, ExternalLink, KeyRound, ShieldCheck, Trash2, XCircle } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { AzureOptions, AzureSummary, azureForm, azureSettings, type AzureForm } from "@/components/credentials/AzureOptions";
import { ProviderTabs } from "@/components/layout/ProviderTabs";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  ErrorState,
  Field,
  Input,
  Modal,
  Skeleton,
  Textarea,
  cx,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { relativeTime } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import type { CredentialStatus } from "@/lib/types";

export default function CredentialsPage() {
  const t = useTranslations("pages.credentials");
  const toast = useToast();
  const { data, loading, error, reload } = useAsync(() => api.credentials.list(), []);

  const [editing, setEditing] = useState<CredentialStatus | null>(null);
  const [secret, setSecret] = useState("");
  const [settingsText, setSettingsText] = useState("");
  const [azure, setAzure] = useState<AzureForm | null>(null);
  const [saving, setSaving] = useState(false);
  const [verifying, setVerifying] = useState<string | null>(null);

  const openEditor = (credential: CredentialStatus) => {
    setEditing(credential);
    setSecret("");
    setSettingsText("");
    setAzure(credential.option_names.includes("deployments") ? azureForm(credential.settings) : null);
  };

  const save = async () => {
    // Prices and deployments can change without the key being typed again.
    const onlyOptions = Boolean(azure && editing?.configured && !secret.trim());
    if (!editing || (!secret.trim() && !onlyOptions)) {
      toast("Paste the API key first.", "warn");
      return;
    }

    let settings: Record<string, unknown> = azure ? azureSettings(azure) : {};
    if (!azure && settingsText.trim()) {
      try {
        settings = JSON.parse(settingsText);
      } catch {
        toast("Provider options must be valid JSON.", "danger");
        return;
      }
    }

    setSaving(true);
    try {
      if (onlyOptions) {
        await api.credentials.saveOptions(editing.provider, settings);
        toast(`${editing.name} options saved.`, "ok");
      } else {
        await api.credentials.save(editing.provider, secret.trim(), editing.name, settings);
        toast(`${editing.name} credential stored (encrypted).`, "ok");
      }
      setEditing(null);
      setSecret("");
      reload();
      // Verify straight away — a typo should surface here, not mid-call.
      verify(editing.provider, { quiet: true });
    } catch (err) {
      toast(err instanceof Error ? err.message : "Save failed", "danger");
    } finally {
      setSaving(false);
    }
  };

  const verify = async (provider: string, options: { quiet?: boolean } = {}) => {
    setVerifying(provider);
    try {
      const result = await api.credentials.verify(provider);
      if (!options.quiet || !result.ok) {
        toast(
          result.ok ? `${provider} credential is valid.` : `${provider}: ${result.error}`,
          result.ok ? "ok" : "danger",
        );
      }
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Verification failed", "danger");
    } finally {
      setVerifying(null);
    }
  };

  const remove = async (provider: string) => {
    if (!confirm(`Delete the stored ${provider} credential?`)) return;
    try {
      await api.credentials.remove(provider);
      toast("Credential deleted.", "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Delete failed", "danger");
    }
  };

  const configured = (data ?? []).filter((c) => c.configured);
  const available = (data ?? []).filter((c) => !c.configured);

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <Badge tone="accent">
            <ShieldCheck className="h-3 w-3" /> {configured.length} configured
          </Badge>
        }
      />

      <ProviderTabs />

      <Card className="mb-4 border-[rgba(56,189,248,0.25)] bg-[var(--info-soft)]">
        <p className="text-xs text-[var(--info)] leading-relaxed">
          Keys are encrypted with the <code>MASTER_KEY</code> from your environment and are never
          returned by the API — only a masked hint. Back that key up: without it, stored credentials
          cannot be decrypted and must be re-entered.
        </p>
      </Card>

      {loading ? (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {Array.from({ length: 6 }).map((_, i) => (
            <Skeleton key={i} className="h-32" />
          ))}
        </div>
      ) : error && !data ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : (
        <div className="space-y-6">
          {configured.length > 0 && (
            <section>
              <h2 className="mb-3 text-xs font-semibold uppercase tracking-[0.13em] text-[var(--text-dim)]">
                Configured
              </h2>
              <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
                {configured.map((credential) => (
                  <CredentialCard
                    key={credential.provider}
                    credential={credential}
                    verifying={verifying === credential.provider}
                    onEdit={() => openEditor(credential)}
                    onVerify={() => verify(credential.provider)}
                    onRemove={() => remove(credential.provider)}
                  />
                ))}
              </div>
            </section>
          )}

          <section>
            <h2 className="mb-3 text-xs font-semibold uppercase tracking-[0.13em] text-[var(--text-dim)]">
              Available providers
            </h2>
            <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
              {available.map((credential) => (
                <CredentialCard
                  key={credential.provider}
                  credential={credential}
                  onEdit={() => openEditor(credential)}
                />
              ))}
            </div>
          </section>
        </div>
      )}

      <Modal
        open={Boolean(editing)}
        onClose={() => setEditing(null)}
        title={editing ? `${editing.name} credential` : ""}
        footer={
          <>
            <Button variant="ghost" onClick={() => setEditing(null)}>
              Cancel
            </Button>
            <Button variant="primary" onClick={save} loading={saving}>
              Save & verify
            </Button>
          </>
        }
      >
        {editing && (
          <div className="space-y-4">
            <div className="flex flex-wrap gap-1.5">
              {editing.modalities.map((m) => (
                <Badge key={m} tone="accent">
                  {m.toUpperCase()}
                </Badge>
              ))}
              {editing.docs_url && (
                <a
                  href={editing.docs_url}
                  target="_blank"
                  rel="noreferrer"
                  className="ml-auto flex items-center gap-1 text-xs text-[var(--accent)] hover:underline"
                >
                  API docs <ExternalLink className="h-3 w-3" />
                </a>
              )}
            </div>

            <Field
              label="API key"
              required={!(azure && editing.configured)}
              hint={
                azure && editing.configured
                  ? "Leave it blank to keep the stored key. Another endpoint needs the key again."
                  : editing.configured
                  ? "Entering a new key replaces the stored one."
                  : "Pasted once, encrypted immediately, never shown again."
              }
            >
              <Input
                value={secret}
                onChange={setSecret}
                type="password"
                placeholder={editing.hint ?? "Paste the key"}
              />
            </Field>

            {azure ? (
              <AzureOptions form={azure} onChange={setAzure} />
            ) : (
              <Field
                label="Provider options (optional)"
                hint='JSON. Azure needs a region, e.g. {"region": "eastasia"}. Self-hosted endpoints use {"base_url": "..."}.'
              >
                <Textarea
                  rows={3}
                  value={settingsText}
                  onChange={setSettingsText}
                  placeholder='{"region": "eastasia"}'
                />
              </Field>
            )}

            {editing.env_fallback_keys.length > 0 && (
              <p className="text-xs text-[var(--text-dim)] leading-relaxed">
                Alternatively set{" "}
                <code className="text-[var(--text-muted)]">
                  {editing.env_fallback_keys.join(" or ")}
                </code>{" "}
                in the environment. The vault takes precedence where both exist.
              </p>
            )}
          </div>
        )}
      </Modal>
    </>
  );
}

function CredentialCard({
  credential,
  verifying,
  onEdit,
  onVerify,
  onRemove,
}: {
  credential: CredentialStatus;
  verifying?: boolean;
  onEdit: () => void;
  onVerify?: () => void;
  onRemove?: () => void;
}) {
  return (
    <Card
      className={cx(
        credential.verified === true && "border-[rgba(52,211,153,0.3)]",
        credential.verified === false && "border-[rgba(248,113,113,0.3)]",
      )}
    >
      <CardHeader
        title={credential.name}
        subtitle={credential.modalities.map((m) => m.toUpperCase()).join(" · ")}
        icon={<KeyRound className="h-4 w-4" />}
        action={
          credential.verified === true ? (
            <Badge tone="ok">
              <CheckCircle2 className="h-3 w-3" /> valid
            </Badge>
          ) : credential.verified === false ? (
            <Badge tone="danger">
              <XCircle className="h-3 w-3" /> invalid
            </Badge>
          ) : credential.configured ? (
            <Badge tone="warn">unverified</Badge>
          ) : undefined
        }
      />

      {credential.configured ? (
        <>
          <p className="font-mono text-xs text-[var(--text-muted)]">{credential.hint}</p>
          {credential.option_names.includes("deployments") && <AzureSummary settings={credential.settings} />}
          {credential.verified_at && (
            <p className="mt-1 text-[10px] text-[var(--text-dim)]">
              checked {relativeTime(credential.verified_at)}
            </p>
          )}
          {credential.error && (
            <p className="mt-1.5 line-clamp-2 text-[10px] text-[var(--danger)]">{credential.error}</p>
          )}
          <div className="mt-3 flex gap-1.5">
            <Button size="sm" onClick={onEdit} className="flex-1">
              {credential.option_names.length > 0 ? "Edit" : "Replace"}
            </Button>
            <Button size="sm" variant="ghost" onClick={onVerify} loading={verifying}>
              Verify
            </Button>
            <Button size="sm" variant="ghost" onClick={onRemove} title="Delete">
              <Trash2 className="h-3 w-3" />
            </Button>
          </div>
        </>
      ) : (
        <Button size="sm" className="w-full" onClick={onEdit}>
          Add key
        </Button>
      )}
    </Card>
  );
}
