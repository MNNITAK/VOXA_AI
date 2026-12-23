"use client";

/**
 * Bottom tabs of the Android app. Always rendered but shown only under
 * `html.in-app` (globals.css), so the server and the browser draw the same.
 */

import { AudioLines, Bell, House, Menu, PhoneCall } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";

import { cx } from "@/components/ui";

const TABS = [
  { id: "today", href: "/personal", icon: House, exact: true },
  { id: "reminders", href: "/personal/reminders", icon: Bell },
  { id: "talk", href: "/personal/talk", icon: AudioLines },
  { id: "calls", href: "/calls", icon: PhoneCall },
] as const;

export function TabBar({ onMore }: { onMore: () => void }) {
  const t = useTranslations("app.tabs");
  const pathname = usePathname();

  return (
    <nav aria-label={t("label")} className="app-tabbar">
      {TABS.map((tab) => {
        const active = "exact" in tab ? pathname === tab.href : pathname.startsWith(tab.href);
        const Icon = tab.icon;
        return (
          <Link
            key={tab.id}
            href={tab.href}
            aria-current={active ? "page" : undefined}
            className={cx("app-tab", active && "is-active")}
          >
            <span className="app-tab-pill">
              <Icon aria-hidden className="h-6 w-6" strokeWidth={active ? 2.2 : 1.8} />
            </span>
            <span>{t(tab.id)}</span>
          </Link>
        );
      })}
      <button type="button" onClick={onMore} className="app-tab">
        <span className="app-tab-pill">
          <Menu aria-hidden className="h-6 w-6" strokeWidth={1.8} />
        </span>
        <span>{t("more")}</span>
      </button>
    </nav>
  );
}
