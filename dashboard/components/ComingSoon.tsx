"use client";

import { ArrowRight } from "lucide-react";
import { useMessages, useTranslations } from "next-intl";

import { NAV_ICONS } from "@/components/layout/nav-icons";
import { PageHeader } from "@/components/layout/Shell";
import { Badge, ButtonLink, Card } from "@/components/ui";
import type { NavItemId } from "@/lib/nav";
import type messages from "@/messages/en.json";

type Soon = typeof messages.soon;

/** What already does part of the job, by planned page. */
const TODAY: Record<keyof Soon["today"], { href: string; item: NavItemId }> = {
  leads: { href: "/contacts", item: "contacts" },
  scheduled: { href: "/calls", item: "calls" },
  knowledge: { href: "/agents", item: "agents" },
  health: { href: "/settings", item: "settings" },
};

const has = <T extends object>(map: T, key: PropertyKey): key is keyof T => key in map;

/** An honest placeholder: what the page will do, and no sample data. */
export function ComingSoon({ id }: { id: NavItemId }) {
  const t = useTranslations();
  const Icon = NAV_ICONS[id];
  const { what, say } = useMessages().soon;
  const today = has(TODAY, id) ? { ...TODAY[id], text: t(`soon.today.${id}`) } : null;

  return (
    <>
      <PageHeader
        title={t(`nav.items.${id}`)}
        actions={<Badge tone="accent">{t("soon.badge")}</Badge>}
      />

      <Card className="max-w-2xl">
        <Icon aria-hidden className="h-6 w-6 text-[var(--accent)]" />
        {has(what, id) && <p className="mt-4 text-base leading-relaxed">{what[id]}</p>}
        {has(say, id) && (
          <div className="mt-5 rounded-lg bg-[var(--surface-2)] px-4 py-3">
            <p className="text-xs text-[var(--text-muted)]">{t("soon.sayLabel")}</p>
            <p className="mt-1 text-sm">“{say[id]}”</p>
          </div>
        )}
        <p className="mt-5 text-sm leading-relaxed text-[var(--text-muted)]">{t("soon.honest")}</p>

        {today ? (
          <div className="mt-5 border-t pt-5">
            <h2 className="text-sm font-medium">{t("soon.meanwhile")}</h2>
            <p className="mt-1 text-sm leading-relaxed text-[var(--text-muted)]">{today.text}</p>
            <ButtonLink href={today.href} className="mt-3">
              {t(`nav.items.${today.item}`)} <ArrowRight aria-hidden className="h-3.5 w-3.5" />
            </ButtonLink>
          </div>
        ) : (
          <ButtonLink href="/" className="mt-5">
            {t("soon.backHome")}
          </ButtonLink>
        )}
      </Card>
    </>
  );
}
