"use client";

/** B2: simulated callers try the agent, and the result says what went well and what to fix. */

import { Check, PhoneCall, TriangleAlert } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { Badge, Button, Card, CardHeader, ErrorState, Skeleton, Spinner } from "@/components/ui";
import { builder, type QualityCheckDetail, type SimulatedCall } from "@/features/b2.api";
import { useOwnerLanguage } from "@/features/b2.form";
import { ApiError } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

const CALLS = 5;
const POLL_MS = 3000;

/** A message by an id the server sent; the id itself if it is newer than this page. */
function useNamed() {
  const t = useTranslations("b2");
  return (group: "checks" | "failed" | "personas", id: string) => {
    const key = `${group}.${id}` as "checks.polite";
    return t.has(key) ? t(key) : id;
  };
}

export function QualityCheckPanel({
  agentId,
  agentVersion,
  prepare,
}: {
  agentId: string;
  agentVersion: number;
  /** Saves what the owner changed, so that the check tries what they see. */
  prepare: () => Promise<boolean>;
}) {
  const t = useTranslations("b2");
  const ownerLanguage = useOwnerLanguage();
  const [polling, setPolling] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const latest = useAsync(
    async () => {
      const [newest] = await builder.checks(agentId);
      const detail = newest ? await builder.check(newest.id) : null;
      setPolling(detail?.status === "queued" || detail?.status === "running");
      return { detail };
    },
    [agentId],
    { pollMs: polling ? POLL_MS : undefined },
  );
  const check = latest.data?.detail ?? null;
  const active = check?.status === "queued" || check?.status === "running";

  const act = async (what: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await what();
      latest.reload();
    } catch (cause) {
      const status = cause instanceof ApiError ? cause.status : 0;
      setError(
        status === 429
          ? t("check.limit")
          : status === 409
            ? t("check.another")
            : cause instanceof Error
              ? cause.message
              : t("check.failed"),
      );
    } finally {
      setBusy(false);
    }
  };

  const start = () =>
    act(async () => {
      if (await prepare()) await builder.startCheck(agentId, CALLS, ownerLanguage);
    });

  return (
    <Card>
      <CardHeader
        title={t("check.title")}
        subtitle={t("check.subtitle", { count: CALLS })}
        icon={<PhoneCall className="h-4 w-4" />}
        action={
          active ? (
            <Button size="sm" loading={busy} onClick={() => act(() => builder.cancelCheck(check.id))}>
              {t("check.cancel")}
            </Button>
          ) : (
            <Button size="sm" variant="primary" loading={busy} onClick={start}>
              {check ? t("check.again") : t("check.start")}
            </Button>
          )
        }
      />
      {error && (
        <p role="alert" className="mb-3 text-sm text-[var(--danger)]">
          {error}
        </p>
      )}
      {latest.loading && !latest.data ? (
        <Skeleton className="h-20" />
      ) : latest.error && !latest.data ? (
        <ErrorState message={latest.error} onRetry={latest.reload} />
      ) : check ? (
        <Result check={check} active={active} stale={check.agent_version !== agentVersion} />
      ) : (
        <p className="text-sm text-[var(--text-muted)]">{t("check.none")}</p>
      )}
    </Card>
  );
}

function Result({
  check,
  active,
  stale,
}: {
  check: QualityCheckDetail;
  active: boolean;
  stale: boolean;
}) {
  const t = useTranslations("b2");
  const named = useNamed();
  const judged = check.passed + check.failed;

  return (
    <div className="space-y-5">
      <div aria-live="polite" className="space-y-1">
        {active ? (
          <p className="flex items-center gap-2 text-sm">
            <Spinner className="h-4 w-4" />
            {t("check.progress", { done: check.results.length, total: check.total })}
          </p>
        ) : judged > 0 ? (
          <p className="text-base font-semibold">
            {check.failed === 0
              ? t("check.allGood", { total: judged })
              : t("check.score", { passed: check.passed, total: judged })}
          </p>
        ) : (
          check.status === "cancelled" && (
            <p className="text-sm text-[var(--text-muted)]">{t("check.cancelled")}</p>
          )
        )}
        {check.error && <p className="text-sm text-[var(--warn)]">{check.error}</p>}
        {stale && !active && <p className="text-xs text-[var(--warn)]">{t("check.stale")}</p>}
      </div>

      {check.to_fix.length > 0 && (
        <section>
          <h4 className="mb-2 flex items-center gap-1.5 text-sm font-semibold">
            <TriangleAlert className="h-4 w-4 text-[var(--warn)]" /> {t("check.toFix")}
          </h4>
          <ul className="space-y-3">
            {check.to_fix.map((item) => (
              <li key={item.check} className="rounded-lg border border-[var(--border)] p-3 text-sm">
                <p className="font-medium">
                  {named("failed", item.check)}{" "}
                  <span className="text-xs font-normal text-[var(--text-dim)]">
                    {t("check.inCalls", { count: item.failed })}
                  </span>
                </p>
                {item.details.map((line) => (
                  <p key={line} className="mt-1 text-[var(--text-muted)]">
                    {line}
                  </p>
                ))}
                {item.fixes.map((line) => (
                  <p key={line} className="mt-1">
                    <span className="font-medium text-[var(--accent)]">{t("check.fix")}</span> {line}
                  </p>
                ))}
              </li>
            ))}
          </ul>
        </section>
      )}

      {check.went_well.length > 0 && (
        <section>
          <h4 className="mb-2 text-sm font-semibold">{t("check.wentWell")}</h4>
          <ul className="space-y-1 text-sm text-[var(--text-muted)]">
            {check.went_well.map((item) => (
              <li key={item.check} className="flex items-start gap-2">
                <Check className="mt-0.5 h-4 w-4 shrink-0 text-[var(--ok)]" />
                {named("checks", item.check)}
              </li>
            ))}
          </ul>
        </section>
      )}

      {check.results.length > 0 && (
        <section>
          <h4 className="mb-2 text-sm font-semibold">{t("check.calls")}</h4>
          <div className="space-y-2">
            {check.results.map((call) => (
              <CallRow key={call.id} call={call} />
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

function CallRow({ call }: { call: SimulatedCall }) {
  const t = useTranslations("b2");
  const named = useNamed();
  const tone = { passed: "ok", failed: "warn", error: "neutral" } as const;

  return (
    <details className="rounded-lg border border-[var(--border)] px-3 py-2 text-sm">
      <summary className="cursor-pointer">
        <span className="mr-2">{named("personas", call.persona)}</span>
        <Badge tone={tone[call.verdict]}>{t(`verdicts.${call.verdict}`)}</Badge>
      </summary>
      <div className="mt-3 space-y-2">
        {call.transcript.length === 0 && (
          <p className="text-[var(--text-muted)]">{t("check.noTranscript")}</p>
        )}
        {call.transcript.map((line, i) => (
          <p key={i}>
            <span className="text-xs text-[var(--text-dim)]">
              {line.role === "agent" ? t("check.agent") : t("check.caller")}
            </span>
            <br />
            {line.text}
          </p>
        ))}
      </div>
    </details>
  );
}
