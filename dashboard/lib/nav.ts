/**
 * Phase 1 navigation (ARCHITECTURE §9.4). Data only: frozen in W0-1, not yet
 * rendered. F6 (dashboard shell) wires it into `components/layout/Shell.tsx`,
 * adds icons and i18n keys, and builds the pages; until then Shell keeps its
 * current menu.
 *
 * `status: "existing"` marks a page that already exists; `"planned"` ones
 * are built by the `owner` workstream. `admin: true` sections render only for
 * platform admins (the server still enforces it).
 */

export type NavStatus = "existing" | "planned";

export interface NavItem {
  /** Stable id, also the i18n key suffix (`nav.<section>.<id>`). */
  id: string;
  label: string;
  href: string;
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
      { id: "calls", label: "Calls", href: "/calls", status: "existing" },
      { id: "scheduled", label: "Scheduled calls", href: "/briefs", status: "planned", owner: "F5" },
      { id: "agents", label: "Agents", href: "/agents", status: "existing" },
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
      { id: "usage", label: "Usage & limits", href: "/account/usage", status: "planned", owner: "F6" },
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
      { id: "providers", label: "Providers & keys", href: "/providers", status: "existing" },
      { id: "platform-dnc", label: "Platform DNC", href: "/admin/platform-dnc", status: "planned", owner: "F3" },
      { id: "health", label: "Health", href: "/admin/health", status: "planned", owner: "F1" },
    ],
  },
];

/** Sections visible to a user; admin sections only for platform admins. */
export function visibleSections(isAdmin: boolean): NavSection[] {
  return NAV.filter((section) => !section.admin || isAdmin);
}
