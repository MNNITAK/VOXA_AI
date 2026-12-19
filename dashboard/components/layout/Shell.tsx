"use client";

/** Application shell: sidebar navigation, health indicator, live-call counter. */

import {
  Activity,
  BarChart3,
  Bot,
  Cable,
  Hash,
  KeyRound,
  LayoutDashboard,
  Megaphone,
  PhoneCall,
  Radio,
  ScrollText,
  Settings,
  Users,
  Waves,
  type LucideIcon,
} from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";

import { SignInButton, Show, UserButton } from "@clerk/nextjs";

import { api } from "@/lib/api";
import type { SystemHealth } from "@/lib/types";
import { Badge, Dot, cx } from "@/components/ui";

interface NavGroup {
  section: string;
  /** Shown to platform admins only. */
  admin?: boolean;
  items: { href: string; label: string; icon: LucideIcon; live?: boolean }[];
}

const NAV: NavGroup[] = [
  {
    section: "Operate",
    items: [
      { href: "/", label: "Dashboard", icon: LayoutDashboard },
      { href: "/monitor", label: "Live Monitor", icon: Radio, live: true },
      { href: "/calls", label: "Calls", icon: PhoneCall },
      { href: "/contacts", label: "Contacts", icon: Users },
      { href: "/campaigns", label: "Campaigns", icon: Megaphone },
    ],
  },
  {
    section: "Configure",
    items: [
      { href: "/agents", label: "Agents", icon: Bot },
      { href: "/numbers", label: "Numbers", icon: Hash },
      { href: "/voices", label: "Voices", icon: Waves },
    ],
  },
  {
    section: "Insight",
    items: [
      { href: "/analytics", label: "Analytics", icon: BarChart3 },
    ],
  },
  {
    // Operator surfaces. A business owner never needs these, and having them
    // sit as peers of Calls and Contacts made the product read like an SRE
    // console rather than something you run a clinic with.
    section: "Admin",
    admin: true,
    items: [
      { href: "/providers", label: "Providers", icon: Cable },
      { href: "/credentials", label: "Credentials", icon: KeyRound },
      { href: "/logs", label: "Logs", icon: ScrollText },
      { href: "/settings", label: "Settings", icon: Settings },
    ],
  },
];

/** Routes shown to people who are not operators, and must carry no chrome. */
const PUBLIC_PREFIXES = ["/try", "/start", "/sign-in", "/sign-up"];

export function Shell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [liveCalls, setLiveCalls] = useState(0);
  const [isAdmin, setIsAdmin] = useState(false);

  // A prospect talking to an agent must not see operator navigation, a health
  // indicator or a live-call counter — none of it is theirs, and it frames a
  // demo as somebody's internal tool.
  const isPublic = PUBLIC_PREFIXES.some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`),
  );

  // Both effects are declared unconditionally — hooks must be — but neither
  // does any work on a public route. A demo page that quietly polled an
  // operator endpoint every five seconds would also fail loudly once these
  // routes sit behind a customer's session rather than the operator key.
  useEffect(() => {
    if (isPublic) return;
    api.meta.health().then(setHealth).catch(() => setHealth(null));
    api.me().then((me) => setIsAdmin(me.is_platform_admin)).catch(() => setIsAdmin(false));
  }, [isPublic]);

  // Poll the live count so the sidebar badge is accurate on every page, not
  // just the monitor. Cheap enough at this interval to not warrant a socket.
  useEffect(() => {
    if (isPublic) return;
    let cancelled = false;
    const tick = () =>
      api.monitor
        .active()
        .then((data) => !cancelled && setLiveCalls(data.count))
        .catch(() => {});
    tick();
    const timer = setInterval(tick, 5_000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [isPublic]);

  if (isPublic) return <>{children}</>;

  // Cosmetic: the API refuses these routes to anyone else.
  const sections = NAV.filter((group) => !group.admin || isAdmin);

  const isActive = (href: string) =>
    href === "/" ? pathname === "/" : pathname.startsWith(href);

  return (
    <div className="flex min-h-screen">
      <aside className="fixed inset-y-0 left-0 z-40 hidden w-60 flex-col border-r bg-[var(--surface-1)]/85 backdrop-blur lg:flex">
        <div className="flex items-center gap-2.5 border-b px-5 py-4">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--accent)]">
            <Activity className="h-4 w-4 text-white" />
          </div>
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold tracking-tight">Voice OS</p>
            <p className="text-[10px] text-[var(--text-dim)]">Self-hosted platform</p>
          </div>
        </div>

        <nav className="flex-1 space-y-5 overflow-y-auto px-3 py-4">
          {sections.map((group) => (
            <div key={group.section}>
              <p className="mb-1.5 px-2 text-[10px] font-semibold uppercase tracking-[0.13em] text-[var(--text-dim)]">
                {group.section}
              </p>
              <div className="space-y-0.5">
                {group.items.map((item) => {
                  const Icon = item.icon;
                  const active = isActive(item.href);
                  return (
                    <Link
                      key={item.href}
                      href={item.href}
                      className={cx(
                        "group flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm transition-colors",
                        active
                          ? "bg-[var(--accent-soft)] font-medium text-[var(--text)]"
                          : "text-[var(--text-muted)] hover:bg-[var(--surface-2)] hover:text-[var(--text)]",
                      )}
                    >
                      <Icon
                        className={cx(
                          "h-4 w-4 shrink-0",
                          active ? "text-[var(--accent)]" : "text-[var(--text-dim)]",
                        )}
                      />
                      <span className="truncate">{item.label}</span>
                      {item.live && liveCalls > 0 && (
                        <span className="ml-auto flex items-center gap-1">
                          <Dot tone="ok" pulse />
                          <span className="text-[11px] tabular-nums text-[var(--ok)]">{liveCalls}</span>
                        </span>
                      )}
                    </Link>
                  );
                })}
              </div>
            </div>
          ))}
        </nav>

        <div className="border-t p-3">
          <Link
            href="/settings"
            className="block rounded-lg bg-[var(--surface-2)] p-2.5 transition-colors hover:bg-[var(--surface-3)]"
          >
            <div className="flex items-center gap-2">
              <Dot tone={health?.status === "ok" ? "ok" : health ? "warn" : "neutral"} />
              <span className="text-xs font-medium">
                {health ? (health.status === "ok" ? "All systems ready" : "Setup incomplete") : "Checking…"}
              </span>
            </div>
            {health && health.problems.length > 0 && (
              <p className="mt-1 pl-4 text-[11px] text-[var(--text-dim)]">
                {health.problems.length} item{health.problems.length === 1 ? "" : "s"} need attention
              </p>
            )}
            {health && (
              <p className="mt-1 pl-4 text-[10px] text-[var(--text-dim)]">
                {Object.values(health.providers_registered).reduce((a, b) => a + b, 0)} providers registered
              </p>
            )}
          </Link>
        </div>

        {/* Who am I, and whose data am I looking at. Worth a permanent slot
            rather than a menu: once requests are scoped by identity, "which
            account is this browser signed into" stops being cosmetic and
            becomes the answer to why the workspace looks empty. */}
        <div className="flex items-center gap-2 border-t p-3">
          <Show when="signed-in">
            <UserButton
              appearance={{ elements: { userButtonAvatarBox: "h-7 w-7" } }}
              showName
            />
          </Show>
          <Show when="signed-out">
            <SignInButton mode="modal">
              <button className="w-full rounded-lg bg-[var(--surface-2)] px-3 py-2 text-left text-xs font-medium transition-colors hover:bg-[var(--surface-3)]">
                Sign in
              </button>
            </SignInButton>
          </Show>
        </div>
      </aside>

      {/* Mobile top bar - the sidebar is desktop-only by design; this is an
          operations console, but it should not be broken on a phone. */}
      <div className="fixed inset-x-0 top-0 z-40 flex items-center gap-3 border-b bg-[var(--surface-1)]/95 px-4 py-3 backdrop-blur lg:hidden">
        <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-[var(--accent)]">
          <Activity className="h-3.5 w-3.5 text-white" />
        </div>
        <span className="text-sm font-semibold">Voice OS</span>
        {liveCalls > 0 && (
          <Badge tone="ok" className="ml-auto">
            <Dot tone="ok" pulse /> {liveCalls} live
          </Badge>
        )}
      </div>

      <main className="min-w-0 flex-1 pt-14 lg:pl-60 lg:pt-0">
        <div className="mx-auto max-w-[1500px] px-4 py-6 sm:px-6 lg:px-8">{children}</div>
      </main>

      {/* Horizontal nav for small screens. */}
      <nav className="fixed inset-x-0 bottom-0 z-40 flex overflow-x-auto border-t bg-[var(--surface-1)]/95 backdrop-blur lg:hidden">
        {sections.flatMap((g) => g.items).map((item) => {
          const Icon = item.icon;
          return (
            <Link
              key={item.href}
              href={item.href}
              className={cx(
                "flex min-w-16 flex-col items-center gap-0.5 px-3 py-2 text-[10px]",
                isActive(item.href) ? "text-[var(--accent)]" : "text-[var(--text-dim)]",
              )}
            >
              <Icon className="h-4 w-4" />
              {item.label.split(" ")[0]}
            </Link>
          );
        })}
      </nav>
    </div>
  );
}

export function PageHeader({
  title,
  description,
  actions,
}: {
  title: string;
  description?: string;
  actions?: ReactNode;
}) {
  return (
    <div className="mb-6 flex flex-wrap items-start justify-between gap-4">
      <div className="min-w-0">
        <h1 className="text-xl font-semibold tracking-tight">{title}</h1>
        {description && (
          <p className="mt-1 max-w-2xl text-sm text-[var(--text-muted)] leading-relaxed">
            {description}
          </p>
        )}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}
