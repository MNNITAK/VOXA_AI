/**
 * Navigation (ARCHITECTURE §9.4). Data only; `components/layout/Shell.tsx`
 * renders it and `components/layout/nav-icons.ts` holds the icons.
 *
 * `status: "planned"` items open the "coming soon" page in `app/[...slug]`.
 * To ship one: add `app/<href>/page.tsx` (it wins over the catch-all) and set
 * its status to `"existing"`. Labels shown to users are `nav.items.<id>` in
 * `messages/*.json`; `label` here is the English reference.
 *
 * `admin: true` sections, and the pages in them, render only for platform admins
 * (the server still enforces it).
 */

import type messages from "@/messages/en.json";

export type NavStatus = "existing" | "planned";

export type NavItemId = keyof typeof messages.nav.items;

export interface NavItem {
  /** Stable id, also the i18n key (`nav.items.<id>`). */
  id: NavItemId;
  label: string;
  href: string;
  /** Other paths that belong to this item and highlight it. */
  also?: string[];
  status: NavStatus;
  /** Workstream that builds the page (planned items). */
  owner?: string;
}

export interface NavSection {
  id: "personal" | "business" | "account" | "admin";
  label: string;
  admin?: boolean;
  items: NavItem[];
}

export const NAV: NavSection[] = [
  {
    id: "personal",
    label: "Personal",
    items: [
      { id: "today", label: "Today", href: "/personal", status: "planned", owner: "P1" },
      { id: "notes", label: "Notes", href: "/personal/notes", status: "planned", owner: "P1" },
      { id: "tasks", label: "Tasks", href: "/personal/tasks", status: "planned", owner: "P1" },
      { id: "reminders", label: "Reminders & Wake-ups", href: "/personal/reminders", status: "planned", owner: "P1" },
      { id: "overnight", label: "Overnight", href: "/personal/overnight", status: "planned", owner: "P2" },
      { id: "connectors", label: "Connectors", href: "/connectors", status: "planned", owner: "F4a" },
      { id: "assistant", label: "Assistant settings", href: "/personal/settings", status: "planned", owner: "P1" },
    ],
  },
  {
    id: "business",
    label: "Business",
    items: [
      { id: "leads", label: "Leads", href: "/leads", status: "planned", owner: "C2" },
      { id: "contacts", label: "Contacts", href: "/contacts", status: "existing" },
      { id: "calls", label: "Calls", href: "/calls", status: "existing" },
      { id: "scheduled", label: "Scheduled calls", href: "/briefs", status: "planned", owner: "F5" },
      { id: "campaigns", label: "Campaigns", href: "/campaigns", status: "existing" },
      { id: "agents", label: "Agents", href: "/agents", status: "existing" },
      { id: "voices", label: "Voices", href: "/voices", status: "existing" },
      { id: "knowledge", label: "Knowledge", href: "/knowledge", status: "planned", owner: "C2" },
      { id: "numbers", label: "Numbers", href: "/numbers", status: "existing" },
      { id: "monitor", label: "Live monitor", href: "/monitor", status: "existing" },
      { id: "analytics", label: "Analytics", href: "/analytics", status: "existing" },
      { id: "integrations", label: "Integrations", href: "/integrations", status: "planned", owner: "F5" },
    ],
  },
  {
    id: "account",
    label: "Account",
    items: [
      { id: "usage", label: "Usage & limits", href: "/account/usage", status: "existing" },
      { id: "compliance", label: "Compliance", href: "/account/compliance", status: "planned", owner: "F3" },
      { id: "export", label: "Export my data", href: "/account/export", status: "planned", owner: "W0-T" },
      { id: "delete", label: "Delete account", href: "/account/delete", status: "planned", owner: "W0-T" },
    ],
  },
  {
    id: "admin",
    label: "Admin",
    admin: true,
    items: [
      { id: "users", label: "Users & approvals", href: "/admin/users", status: "planned", owner: "F1" },
      { id: "dids", label: "DIDs & registration", href: "/admin/numbers", status: "planned", owner: "F1" },
      { id: "pools", label: "Global pools & kill switch", href: "/admin/pools", status: "planned", owner: "F3" },
      { id: "providers", label: "Providers & keys", href: "/providers", also: ["/credentials"], status: "existing" },
      { id: "platform-dnc", label: "Platform DNC", href: "/admin/platform-dnc", status: "planned", owner: "F3" },
      { id: "health", label: "Health", href: "/admin/health", status: "planned", owner: "F1" },
      { id: "logs", label: "Logs", href: "/logs", status: "existing" },
      { id: "settings", label: "System settings", href: "/settings", status: "existing" },
    ],
  },
];

/** Sections visible to a user; admin sections only for platform admins. */
export function visibleSections(isAdmin: boolean): NavSection[] {
  return NAV.filter((section) => !section.admin || isAdmin);
}

const ITEMS = NAV.flatMap((section) => section.items);

/** The item a path belongs to: the longest matching href, so `/personal/notes`
 *  is Notes and not Today. */
export function activeItem(pathname: string): NavItem | undefined {
  let best: NavItem | undefined;
  let length = 0;
  for (const item of ITEMS) {
    for (const href of [item.href, ...(item.also ?? [])]) {
      if ((pathname === href || pathname.startsWith(`${href}/`)) && href.length > length) {
        best = item;
        length = href.length;
      }
    }
  }
  return best;
}

/** Whether a path belongs to the Admin section. */
export function isAdminPath(pathname: string): boolean {
  const item = activeItem(pathname);
  return NAV.some((section) => section.admin && section.items.some((i) => i === item));
}

/** The planned page at exactly this path, for the "coming soon" route. */
export function plannedItem(pathname: string): NavItem | undefined {
  return ITEMS.find((item) => item.status === "planned" && item.href === pathname);
}
