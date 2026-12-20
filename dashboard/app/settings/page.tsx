"use client";

/** System status and setup checklist. */

import { AlertTriangle, CheckCircle2, Server, Settings as SettingsIcon } from "lucide-react";
import { useTranslations } from "next-intl";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, ButtonLink, Card, CardHeader, Dot, ErrorState, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import { warningTexts } from "@/lib/warnings";

export default function SettingsPage() {
  const t = useTranslations("pages.settings");
  const warn = useTranslations("warnings");
  const health = useAsync(() => api.meta.health(), [], { pollMs: 30_000 });
  const languages = useAsync(() => api.meta.languages(), []);
  const credentials = useAsync(() => api.credentials.list(), []);

  const data = health.data;
  const warnings = warningTexts(warn, data?.warnings);
  const configured = (credentials.data ?? []).filter((c) => c.configured);
  const verified = configured.filter((c) => c.verified === true);

  const checks = [
    {
      label: "Credential encryption key",
      ok: data?.master_key_set ?? false,
      detail: data?.master_key_set
        ? "MASTER_KEY is set — stored credentials survive restarts."
        : "MASTER_KEY is unset. Credentials are encrypted with a temporary key and become unreadable on restart. Generate one with: python -m scripts.generate_key",
    },
    {
      label: "Media transport",
      ok: data?.livekit_configured ?? false,
      detail: data?.livekit_configured
        ? "LiveKit is configured for WebRTC and SIP audio."
        : "Set LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET before placing calls.",
    },
    {
      label: "Telephony trunk",
      ok: data?.sip_configured ?? false,
      detail: data?.sip_configured
        ? "A SIP trunk is configured for outbound PSTN calls."
        : "Set SIP_TRUNK_ID to dial real phone numbers. Browser test calls work without it.",
    },
    {
      label: "Sign-in",
      ok: data?.auth_mode === "clerk",
      detail:
        data?.auth_mode === "clerk"
          ? "Every API request needs a signed-in user."
          : "AUTH_PROVIDER is not clerk, so the API is open. Local development only.",
      optional: true,
    },
    {
      label: "Provider credentials",
      ok: verified.length > 0,
      detail:
        verified.length > 0
          ? `${verified.length} of ${configured.length} stored credentials verified against their provider.`
          : "No verified provider credentials. Add at least one STT, one TTS and one LLM key.",
    },
  ];

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          data && (
            <Badge tone={data.status === "ok" ? "ok" : "warn"}>
              <Dot tone={data.status === "ok" ? "ok" : "warn"} />
              {data.status === "ok" ? "Ready" : "Setup incomplete"}
            </Badge>
          )
        }
      />

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader
            title="Setup checklist"
            subtitle="Everything required before a live call will connect"
            icon={<SettingsIcon className="h-4 w-4" />}
          />
          {health.loading && !data ? (
            <Skeleton className="h-64" />
          ) : !data ? (
            <ErrorState message={health.error ?? ""} onRetry={health.reload} />
          ) : (
            <div className="space-y-3">
              {checks.map((check) => (
                <div
                  key={check.label}
                  className="flex items-start gap-3 rounded-lg border bg-[var(--surface-2)] p-3"
                >
                  {check.ok ? (
                    <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-[var(--ok)]" />
                  ) : (
                    <AlertTriangle
                      className={
                        check.optional
                          ? "mt-0.5 h-4 w-4 shrink-0 text-[var(--text-dim)]"
                          : "mt-0.5 h-4 w-4 shrink-0 text-[var(--warn)]"
                      }
                    />
                  )}
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <p className="text-sm font-medium">{check.label}</p>
                      {check.optional && !check.ok && <Badge>optional</Badge>}
                    </div>
                    <p className="mt-0.5 text-xs text-[var(--text-muted)] leading-relaxed">
                      {check.detail}
                    </p>
                  </div>
                </div>
              ))}
            </div>
          )}

          {data && data.problems.length > 0 && (
            <div className="mt-4 rounded-lg border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] p-3">
              <p className="mb-1.5 text-xs font-medium text-[var(--warn)]">
                Reported by the control plane
              </p>
              <ul className="space-y-1 text-xs text-[var(--warn)] leading-relaxed">
                {data.problems.map((problem) => (
                  <li key={problem}>· {problem}</li>
                ))}
              </ul>
            </div>
          )}

          {warnings.length > 0 && (
            <div
              role="status"
              className="mt-4 rounded-lg border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] p-3"
            >
              <p className="mb-1.5 text-xs font-medium text-[var(--warn)]">
                {warn("title")}
              </p>
              <ul className="space-y-1 text-xs text-[var(--warn)] leading-relaxed">
                {warnings.map((warning) => (
                  <li key={warning}>· {warning}</li>
                ))}
              </ul>
            </div>
          )}
        </Card>

        <div className="space-y-4">
          <Card>
            <CardHeader title="Deployment" icon={<Server className="h-4 w-4" />} />
            <dl className="space-y-2 text-sm">
              <Row label="Environment">{data?.environment ?? "—"}</Row>
              <Row label="STT providers">{data?.providers_registered.stt ?? 0}</Row>
              <Row label="TTS providers">{data?.providers_registered.tts ?? 0}</Row>
              <Row label="LLM providers">{data?.providers_registered.llm ?? 0}</Row>
              <Row label="Languages">{languages.data?.length ?? 0}</Row>
              <Row label="Credentials stored">{configured.length}</Row>
            </dl>
          </Card>

          <Card>
            <CardHeader title="Quick links" />
            <div className="space-y-2">
              <ButtonLink href="/credentials" size="sm" className="w-full">
                Manage credentials
              </ButtonLink>
              <ButtonLink href="/providers" size="sm" className="w-full">
                Provider health
              </ButtonLink>
              <ButtonLink href="/agents" size="sm" className="w-full">
                Configure agents
              </ButtonLink>
            </div>
          </Card>

          <Card>
            <CardHeader title="Configuration reference" />
            <div className="space-y-2 font-mono text-[11px] text-[var(--text-dim)] leading-relaxed">
              <p>MASTER_KEY — credential encryption</p>
              <p>DATABASE_URL — Postgres (with pgvector)</p>
              <p>LIVEKIT_URL / _API_KEY / _API_SECRET</p>
              <p>SIP_TRUNK_ID / SIP_DOMAIN</p>
              <p>AUTH_PROVIDER / AUTH_ISSUER / AUTH_AUTHORIZED_PARTIES</p>
              <p>SERVICE_TOKEN / PROXY_SECRET</p>
              <p>LOG_LEVEL / LOG_JSON</p>
            </div>
            <p className="mt-3 text-xs text-[var(--text-muted)] leading-relaxed">
              Set these in <code className="text-[var(--text)]">.env</code>. Provider API keys belong
              in the encrypted vault, not here.
            </p>
          </Card>
        </div>
      </div>
    </>
  );
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-3">
      <dt className="text-xs text-[var(--text-muted)]">{label}</dt>
      <dd className="text-sm tabular-nums">{children}</dd>
    </div>
  );
}
