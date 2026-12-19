"use client";

import { PhoneOff, Search, Users } from "lucide-react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, Card, EmptyState, ErrorState, Input, Select, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";
import { relativeTime, titleCase } from "@/lib/format";
import { useAsync, useDebounced } from "@/lib/hooks";

/** Pipeline order, which is also the order the tiles are shown in. */
const STAGES = ["new", "contacted", "qualified", "booked", "won", "lost"] as const;

const STAGE_TONE: Record<string, "accent" | "info" | "ok" | "warn" | "danger" | undefined> = {
  new: undefined,
  contacted: "info",
  qualified: "accent",
  booked: "ok",
  won: "ok",
  lost: "warn",
  do_not_call: "danger",
};

export default function ContactsPage() {
  const t = useTranslations("pages.contacts");
  const [search, setSearch] = useState("");
  const [stage, setStage] = useState("");
  const [followUp, setFollowUp] = useState(false);

  const query = useDebounced(search);
  const { data, loading, error, reload } = useAsync(
    () =>
      api.contacts.list({
        search: query.trim() || undefined,
        stage: stage || undefined,
        needs_follow_up: followUp || undefined,
        limit: 100,
      }),
    [query, stage, followUp],
  );
  const stages = useAsync(() => api.contacts.pipeline(), []);
  const pipeline = stages.data;

  const contacts = data?.items ?? [];

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
      />

      {/* Clicking a tile filters the list, so the pipeline doubles as
          navigation rather than being decoration above a table. */}
      {stages.error && !pipeline ? (
        // One message is enough when the list below failed too.
        data && (
          <Card className="mb-4">
            <ErrorState message={stages.error} onRetry={stages.reload} />
          </Card>
        )
      ) : (
        <div className="mb-4 grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-7">
          <button
            onClick={() => {
              setStage("");
              setFollowUp(false);
            }}
            className={cardCx(!stage && !followUp)}
          >
            <span className="text-lg font-semibold">{pipeline?.total ?? "—"}</span>
            <span className="text-[11px] text-[var(--text-muted)]">Everyone</span>
          </button>

          {STAGES.map((key) => (
            <button
              key={key}
              onClick={() => {
                setStage(stage === key ? "" : key);
                setFollowUp(false);
              }}
              className={cardCx(stage === key)}
            >
              <span className="text-lg font-semibold">{pipeline ? (pipeline.stages[key] ?? 0) : "—"}</span>
              <span className="text-[11px] text-[var(--text-muted)]">{titleCase(key)}</span>
            </button>
          ))}
        </div>
      )}

      <Card className="mb-4">
        <div className="flex flex-wrap items-end gap-3">
          <div className="min-w-[220px] flex-1">
            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-dim)]" />
              <Input
                className="pl-8"
                placeholder="Name, phone, email or company"
                value={search}
                onChange={setSearch}
              />
            </div>
          </div>

          <Select
            value={stage}
            onChange={setStage}
            placeholder="All stages"
            options={[...STAGES, "do_not_call"].map((s) => ({
              value: s,
              label: titleCase(s),
            }))}
          />

          <label className="flex cursor-pointer items-center gap-2 pb-2 text-xs text-[var(--text-muted)]">
            <input
              type="checkbox"
              checked={followUp}
              onChange={(e) => setFollowUp(e.target.checked)}
            />
            Needs follow-up
            {pipeline?.awaiting_follow_up ? (
              <Badge tone="warn">{pipeline.awaiting_follow_up}</Badge>
            ) : null}
          </label>
        </div>
      </Card>

      {loading ? (
        <div className="space-y-2">
          {Array.from({ length: 6 }).map((_, i) => (
            <Skeleton key={i} className="h-14" />
          ))}
        </div>
      ) : error && !data ? (
        <Card>
          <ErrorState
            message={error}
            onRetry={() => {
              reload();
              stages.reload();
            }}
          />
        </Card>
      ) : !contacts.length ? (
        <Card>
          <EmptyState
            icon={<Users className="h-8 w-8" />}
            title={search || stage || followUp ? "Nothing matches that" : "No contacts yet"}
            description={
              search || stage || followUp
                ? "Try a different search or clear the filters."
                : "Contacts appear here automatically the first time someone calls you, or you call them."
            }
          />
        </Card>
      ) : (
        <Card className="overflow-hidden p-0">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="border-b text-left text-[11px] uppercase tracking-wide text-[var(--text-dim)]">
                <tr>
                  <th className="px-4 py-2.5 font-medium">Contact</th>
                  <th className="px-4 py-2.5 font-medium">Stage</th>
                  <th className="px-4 py-2.5 font-medium">Calls</th>
                  <th className="px-4 py-2.5 font-medium">Last contacted</th>
                  <th className="px-4 py-2.5 font-medium">Next action</th>
                </tr>
              </thead>
              <tbody>
                {contacts.map((contact) => (
                  <tr key={contact.id} className="border-b last:border-0 hover:bg-[var(--surface-2)]">
                    <td className="px-4 py-2.5">
                      <Link href={`/contacts/${contact.id}`} className="group block">
                        <span className="font-medium group-hover:text-[var(--accent)]">
                          {contact.name || contact.phone_number}
                        </span>
                        {contact.name && (
                          <span className="ml-2 text-xs text-[var(--text-dim)]">
                            {contact.phone_number}
                          </span>
                        )}
                        {contact.company && (
                          <div className="text-xs text-[var(--text-muted)]">{contact.company}</div>
                        )}
                      </Link>
                    </td>
                    <td className="px-4 py-2.5">
                      <span className="inline-flex items-center gap-1.5">
                        <Badge tone={STAGE_TONE[contact.stage]}>{titleCase(contact.stage)}</Badge>
                        {contact.do_not_call && (
                          <PhoneOff className="h-3 w-3 text-[var(--danger)]" aria-label="Do not call" />
                        )}
                      </span>
                    </td>
                    <td className="px-4 py-2.5 text-[var(--text-muted)]">{contact.call_count}</td>
                    <td className="px-4 py-2.5 text-[var(--text-muted)]">
                      {contact.last_contacted_at ? relativeTime(contact.last_contacted_at) : "—"}
                    </td>
                    <td className="max-w-[280px] truncate px-4 py-2.5 text-[var(--text-muted)]">
                      {contact.next_action || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {data && data.total > contacts.length && (
        <p className="mt-3 text-xs text-[var(--text-dim)]">
          Showing {contacts.length} of {data.total}. Narrow the search to see the rest.
        </p>
      )}
    </>
  );
}

function cardCx(active: boolean): string {
  return [
    "flex flex-col items-start gap-0.5 rounded-lg border px-3 py-2 text-left transition-colors",
    active
      ? "border-[var(--accent)] bg-[var(--accent-soft)]"
      : "border-[var(--border)] bg-[var(--surface-1)] hover:border-[var(--border-strong)]",
  ].join(" ");
}
