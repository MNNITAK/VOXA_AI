"use client";

/** Application shell: navigation, language, live-call count and account menu. */

import { ArrowLeft, AudioLines, ChevronRight, House, Menu, X } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useEffect, useId, useState, type ReactNode } from "react";

import { SignInButton, Show, UserButton } from "@clerk/nextjs";

import { SignupRefused, isSignupRefusal } from "@/components/auth/SignupRefused";
import { LanguageSwitch } from "@/components/layout/LanguageSwitch";
import { NAV_ICONS } from "@/components/layout/nav-icons";
import { TabBar } from "@/components/native/TabBar";
import { Badge, ButtonLink, Card, Dot, ErrorState, Skeleton, cx } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import { activeItem, isAdminPath, visibleSections, type NavItem, type NavSection } from "@/lib/nav";
import { SessionProvider, useSession } from "@/lib/session";
import { useStored } from "@/lib/storage";
import { useDialog } from "@/lib/useDialog";
import { warningTexts } from "@/lib/warnings";

/**
 * Routes drawn without the shell. They must not call the API either: some are
 * open to signed-out visitors, and an agent demo is not the place for somebody's
 * internal navigation.
 */
const BARE_PREFIXES = ["/try", "/start", "/sign-in", "/sign-up", "/legal", "/app"];

export function Shell({ children, signIn }: { children: ReactNode; signIn: boolean }) {
  const pathname = usePathname();
  const bare = BARE_PREFIXES.some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`),
  );
  if (bare) return <>{children}</>;

  return (
    <SessionProvider>
      <Frame signIn={signIn}>{children}</Frame>
    </SessionProvider>
  );
}

function Frame({ children, signIn }: { children: ReactNode; signIn: boolean }) {
  const t = useTranslations("shell");
  const pathname = usePathname();
  const { code, reload } = useSession();
  const refused = isSignupRefusal(code);
  const liveCalls = useLiveCalls(!refused);

  // Remembers where the menu was opened, so following a link closes it.
  const [menuPath, setMenuPath] = useState<string | null>(null);
  const menuOpen = menuPath === pathname;
  const closeMenu = () => setMenuPath(null);
  const drawer = useDialog<HTMLDivElement>(menuOpen, closeMenu);

  if (refused) return <SignupRefused code={code} onRetry={reload} />;

  const menu = <SideMenu pathname={pathname} liveCalls={liveCalls} signIn={signIn} />;

  return (
    <div className="flex min-h-screen">
      <a
        href="#content"
        className="sr-only z-[70] rounded-lg bg-[var(--accent)] px-3 py-2 text-sm text-white focus:not-sr-only focus:fixed focus:left-3 focus:top-3"
      >
        {t("skip")}
      </a>

      <aside className="fixed inset-y-0 left-0 z-40 hidden w-64 flex-col border-r bg-[var(--surface-1)] lg:flex">
        <div className="border-b px-5 py-4">
          <Brand />
        </div>
        {menu}
      </aside>

      <header className="app-topbar fixed inset-x-0 top-0 z-40 flex h-14 items-center gap-3 border-b bg-[var(--surface-1)] px-4 lg:hidden">
        <span className="web-only min-w-0">
          <Brand />
        </span>
        <AppBarTitle pathname={pathname} />
        {liveCalls > 0 && (
          <Badge tone="ok" className="ml-auto">
            <Dot tone="ok" pulse /> {t("live", { count: liveCalls })}
          </Badge>
        )}
        <button
          type="button"
          onClick={() => setMenuPath(pathname)}
          aria-label={t("openMenu")}
          aria-expanded={menuOpen}
          className={cx(
            "web-only -mr-2 grid h-10 w-10 place-items-center rounded-lg text-[var(--text-muted)] hover:bg-[var(--surface-2)]",
            !liveCalls && "ml-auto",
          )}
        >
          <Menu className="h-5 w-5" />
        </button>
      </header>

      {menuOpen && (
        <div className="app-menu-wrap fixed inset-0 z-50 lg:hidden">
          <div className="ui-scrim absolute inset-0 bg-black/70" onClick={closeMenu} />
          <div
            ref={drawer}
            role="dialog"
            aria-modal="true"
            aria-label={t("menu")}
            tabIndex={-1}
            onClick={(event) => (event.target as Element).closest("a") && closeMenu()}
            className="app-menu absolute inset-y-0 right-0 flex w-72 max-w-[85vw] flex-col border-l bg-[var(--surface-1)] shadow-2xl"
          >
            <div className="flex h-14 items-center justify-between border-b px-4">
              <span className="text-sm font-semibold">{t("menu")}</span>
              <button
                type="button"
                onClick={closeMenu}
                aria-label={t("closeMenu")}
                className="-mr-2 grid h-10 w-10 place-items-center rounded-lg text-[var(--text-muted)] hover:bg-[var(--surface-2)]"
              >
                <X className="h-5 w-5" />
              </button>
            </div>
            {menu}
          </div>
        </div>
      )}

      <main id="content" tabIndex={-1} className="min-w-0 flex-1 pt-14 outline-none lg:pl-64 lg:pt-0">
        <div className="mx-auto max-w-[1500px] px-4 py-6 sm:px-6 lg:px-8">
          {isAdminPath(pathname) ? <AdminOnly>{children}</AdminOnly> : children}
        </div>
      </main>
      <TabBar onMore={() => setMenuPath(pathname)} />
    </div>
  );
}

/**
 * Admin pages call routes that refuse everyone else, so they are not mounted,
 * and send nothing, until the visitor is known to be an admin.
 */
function AdminOnly({ children }: { children: ReactNode }) {
  const t = useTranslations();
  const { isAdmin, settled, error, reload } = useSession();

  if (isAdmin) return children;
  if (!settled) return <Skeleton className="h-64" />;
  if (error) {
    return (
      <Card>
        <ErrorState message={error} onRetry={reload} />
      </Card>
    );
  }
  return (
    <>
      <PageHeader title={t("errors.adminTitle")} description={t("errors.adminBody")} />
      <ButtonLink href="/">{t("common.backHome")}</ButtonLink>
    </>
  );
}

function Brand() {
  const t = useTranslations("shell");
  return (
    <Link href="/" className="flex min-w-0 items-center gap-2.5">
      <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--accent)]">
        <AudioLines aria-hidden className="h-4 w-4 text-white" />
      </span>
      <span className="min-w-0">
        <span className="block truncate text-sm font-semibold tracking-tight">Voxa AI</span>
        <span className="hidden truncate text-[11px] text-[var(--text-dim)] lg:block">
          {t("tagline")}
        </span>
      </span>
    </Link>
  );
}

/** Polled so the count is right on every page, not just the monitor. */
function useLiveCalls(enabled: boolean): number {
  const [count, setCount] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    const tick = () => {
      if (document.hidden) return;
      api.monitor
        .active()
        .then((data) => !cancelled && setCount(data.count))
        .catch(() => {});
    };
    tick();
    const timer = setInterval(tick, 5_000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [enabled]);

  return count;
}

/* ------------------------------------------------------------------ */
/*  Menu: the same in the sidebar and the small-screen drawer          */
/* ------------------------------------------------------------------ */

const LINK =
  "flex items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-sm transition-colors min-h-9 lg:min-h-8";
const LINK_ACTIVE = "bg-[var(--accent-soft)] font-medium text-[var(--text)]";
const LINK_IDLE = "text-[var(--text-muted)] hover:bg-[var(--surface-2)] hover:text-[var(--text)]";

function SideMenu({
  pathname,
  liveCalls,
  signIn,
}: {
  pathname: string;
  liveCalls: number;
  signIn: boolean;
}) {
  const t = useTranslations();
  const { isAdmin } = useSession();
  const active = activeItem(pathname);
  const home = pathname === "/";

  return (
    <>
      <nav aria-label={t("shell.mainNav")} className="flex-1 space-y-4 overflow-y-auto px-3 py-4">
        <Link
          href="/"
          aria-current={home ? "page" : undefined}
          className={cx(LINK, home ? LINK_ACTIVE : LINK_IDLE)}
        >
          <House
            aria-hidden
            className={cx("h-4 w-4 shrink-0", home ? "text-[var(--accent)]" : "text-[var(--text-dim)]")}
          />
          {t("common.home")}
        </Link>

        {visibleSections(isAdmin).map((section) => (
          <Section key={section.id} section={section} active={active} liveCalls={liveCalls} />
        ))}
      </nav>

      <div className="space-y-3 border-t p-3">
        {isAdmin && <HealthSummary />}
        <LanguageSwitch className="px-1" />
        {signIn ? (
          <>
            <Show when="signed-in">
              <UserButton
                appearance={{ elements: { userButtonAvatarBox: "h-7 w-7" } }}
                showName
              />
            </Show>
            <Show when="signed-out">
              <SignInButton mode="modal">
                <button className="w-full rounded-lg bg-[var(--surface-2)] px-3 py-2 text-left text-xs font-medium transition-colors hover:bg-[var(--surface-3)]">
                  {t("shell.signIn")}
                </button>
              </SignInButton>
            </Show>
          </>
        ) : (
          <p className="px-1 text-[11px] text-[var(--text-dim)]">{t("shell.localMode")}</p>
        )}
      </div>
    </>
  );
}

function Section({
  section,
  active,
  liveCalls,
}: {
  section: NavSection;
  active: NavItem | undefined;
  liveCalls: number;
}) {
  const t = useTranslations("nav");
  const listId = useId();
  const [stored, store] = useStored(`voxa:nav:${section.id}`);

  // The section you are in is always open; hiding the current page's own link
  // would leave no sign of where you are.
  const current = section.items.some((item) => item.id === active?.id);
  const open = current || (stored ? stored === "open" : section.id !== "admin");

  return (
    <div>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={listId}
        disabled={current}
        onClick={() => store(open ? "closed" : "open")}
        className="mb-1 flex w-full items-center gap-1 rounded-md px-2 py-1 text-left text-xs font-semibold text-[var(--text-dim)] transition-colors enabled:hover:text-[var(--text)]"
      >
        {t(`sections.${section.id}`)}
        {!current && (
          <ChevronRight
            aria-hidden
            className={cx("ml-auto h-3.5 w-3.5 transition-transform", open && "rotate-90")}
          />
        )}
      </button>
      <ul id={listId} hidden={!open} className="space-y-0.5">
        {section.items.map((item) => (
          <li key={item.id}>
            <NavLink item={item} active={item.id === active?.id} liveCalls={liveCalls} />
          </li>
        ))}
      </ul>
    </div>
  );
}

function NavLink({
  item,
  active,
  liveCalls,
}: {
  item: NavItem;
  active: boolean;
  liveCalls: number;
}) {
  const t = useTranslations();
  const Icon = NAV_ICONS[item.id];

  return (
    <Link
      href={item.href}
      aria-current={active ? "page" : undefined}
      className={cx(LINK, active ? LINK_ACTIVE : LINK_IDLE)}
    >
      <Icon
        aria-hidden
        className={cx("h-4 w-4 shrink-0", active ? "text-[var(--accent)]" : "text-[var(--text-dim)]")}
      />
      <span className="min-w-0 truncate">{t(`nav.items.${item.id}`)}</span>
      {item.id === "monitor" && liveCalls > 0 && (
        <span className="ml-auto flex items-center gap-1">
          <Dot tone="ok" pulse />
          <span className="text-[11px] tabular-nums text-[var(--ok)]">{liveCalls}</span>
        </span>
      )}
    </Link>
  );
}

function HealthSummary() {
  const t = useTranslations("shell");
  const warn = useTranslations("warnings");
  const { data: health } = useAsync(() => api.meta.health(), []);
  if (!health) return null;
  const warnings = warningTexts(warn, health.warnings);

  return (
    <Link
      href="/settings"
      className="block rounded-lg bg-[var(--surface-2)] p-2.5 transition-colors hover:bg-[var(--surface-3)]"
    >
      <span className="flex items-center gap-2 text-xs font-medium">
        <Dot tone={health.status === "ok" && warnings.length === 0 ? "ok" : "warn"} />
        {health.status !== "ok"
          ? t("systemIncomplete")
          : warnings.length > 0
            ? t("systemWarnings", { count: warnings.length })
            : t("systemReady")}
      </span>
      {warnings.map((warning) => (
        <span key={warning} className="mt-1 block pl-4 text-[11px] text-[var(--warn)]">
          {warning}
        </span>
      ))}
      {health.problems.length > 0 && (
        <span className="mt-1 block pl-4 text-[11px] text-[var(--text-dim)]">
          {t("systemProblems", { count: health.problems.length })}
        </span>
      )}
    </Link>
  );
}

/* ------------------------------------------------------------------ */

/** Pages that sit on a bottom tab: no back arrow there. */
const TAB_ROOTS = ["/personal", "/personal/reminders", "/personal/talk", "/calls"];

/**
 * The app's top bar: the page's name, with a back arrow below the tabs. Hidden
 * on the website, which shows the brand and the menu button instead.
 */
function AppBarTitle({ pathname }: { pathname: string }) {
  const t = useTranslations();
  const router = useRouter();
  const item = activeItem(pathname);
  const title = pathname === "/personal/talk" ? t("app.talk.title") : item ? t(`nav.items.${item.id}`) : "Voxa";
  return (
    <span className="app-only min-w-0 flex-1 items-center gap-1">
      {!TAB_ROOTS.includes(pathname) && (
        <button
          type="button"
          onClick={() => (history.length > 1 ? history.back() : router.push(item?.href ?? "/personal"))}
          aria-label={t("app.back")}
          className="-ml-2 grid h-12 w-12 shrink-0 place-items-center rounded-full"
        >
          <ArrowLeft aria-hidden className="h-6 w-6" />
        </button>
      )}
      <span className="truncate text-[22px] leading-7">{title}</span>
    </span>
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
  // In the app the top bar already names a section's main page; a detail page
  // (one call, one lead) keeps its own title, which says which one it is.
  const pathname = usePathname();
  const isNavRoot = pathname === "/personal/talk" || activeItem(pathname)?.href === pathname;
  return (
    <div className="page-header mb-6 flex flex-wrap items-start justify-between gap-4">
      <title>{`${title} · Voxa AI`}</title>
      <div className="min-w-0">
        <h1 className={cx(isNavRoot && "page-title", "text-xl font-semibold tracking-tight")}>{title}</h1>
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
