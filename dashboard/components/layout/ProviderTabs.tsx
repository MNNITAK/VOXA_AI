"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";

import { cx } from "@/components/ui";

const TABS = [
  { id: "providers", href: "/providers" },
  { id: "credentials", href: "/credentials" },
] as const;

/** "Providers & keys" is one menu item over two pages. */
export function ProviderTabs() {
  const t = useTranslations("providerTabs");
  const pathname = usePathname();
  return (
    <nav aria-label={t("label")} className="mb-5 flex gap-1">
      {TABS.map(({ id, href }) => (
        <Link
          key={id}
          href={href}
          aria-current={pathname === href ? "page" : undefined}
          className={cx(
            "rounded-lg px-3 py-1.5 text-sm transition-colors",
            pathname === href
              ? "bg-[var(--surface-3)] font-medium"
              : "text-[var(--text-muted)] hover:text-[var(--text)]",
          )}
        >
          {t(id)}
        </Link>
      ))}
    </nav>
  );
}
