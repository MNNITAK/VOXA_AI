/**
 * The Android app (`mobile/`) is this website in a Capacitor shell. Its plugins
 * are reached through the bridge Capacitor injects, so the website needs no
 * Capacitor package and behaves exactly as before in a browser.
 */

/** Added to the WebView's user agent by `mobile/capacitor.config.ts`. */
export const APP_USER_AGENT = "VoxaApp";
/** Package that receives the sign-in hand-off; never another app. */
export const APP_PACKAGE = "work.voidcraft.voxa";
/** `voxa://signin?ticket=…&state=…` is how Chrome hands a session back. */
export const APP_SCHEME = "voxa";

type Listener = { remove: () => Promise<void> | void };
type Plugin = Record<string, (...args: never[]) => unknown> & {
  addListener?: (event: string, handler: (data: never) => void) => Promise<Listener> | Listener;
};

interface CapacitorGlobal {
  isNativePlatform?: () => boolean;
  Plugins?: Record<string, Plugin | undefined>;
}

function capacitor(): CapacitorGlobal | undefined {
  if (typeof window === "undefined") return undefined;
  return (window as unknown as { Capacitor?: CapacitorGlobal }).Capacitor;
}

/** Inside the Voxa app, not a browser. */
export function inApp(): boolean {
  if (typeof window === "undefined") return false;
  return Boolean(capacitor()?.isNativePlatform?.()) || navigator.userAgent.includes(APP_USER_AGENT);
}

/** A plugin of the app, or undefined in a browser or an older app. */
export function plugin<T>(name: string): T | undefined {
  return capacitor()?.Plugins?.[name] as T | undefined;
}

type Haptics = { impact: (options: { style: "LIGHT" | "MEDIUM" | "HEAVY" }) => Promise<void> };

/** A short tap of the vibration motor. Silent where there is none. */
export function tap(style: "LIGHT" | "MEDIUM" | "HEAVY" = "LIGHT"): void {
  plugin<Haptics>("Haptics")?.impact({ style }).catch(() => {});
}

type Browser = { open: (options: { url: string; toolbarColor?: string }) => Promise<void> };

/** Opens a page in a Chrome tab over the app; in a browser, in a new tab. */
export async function openInBrowser(url: string): Promise<void> {
  const browser = plugin<Browser>("Browser");
  if (browser) {
    await browser.open({ url, toolbarColor: "#08090c" });
    return;
  }
  window.open(url, "_blank", "noopener");
}

const STATE_KEY = "voxa.signin.state";
/** How long a sign-in started in Chrome may take. */
const STATE_TTL_MS = 10 * 60 * 1000;

/**
 * Starts sign-in in Chrome, where Google allows it. The random state comes back
 * with the ticket, so a link from somewhere else cannot sign the app in to
 * another account.
 */
export async function startAppSignIn(): Promise<void> {
  const bytes = crypto.getRandomValues(new Uint8Array(24));
  const state = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  localStorage.setItem(STATE_KEY, JSON.stringify({ state, at: Date.now() }));
  await openInBrowser(`${window.location.origin}/app/sign-in?state=${state}`);
}

/** True once, for the state that `startAppSignIn` saved, if it is recent. */
export function takeSignInState(state: string | null): boolean {
  const saved = localStorage.getItem(STATE_KEY);
  localStorage.removeItem(STATE_KEY);
  if (!saved || !state) return false;
  try {
    const { state: expected, at } = JSON.parse(saved) as { state: string; at: number };
    return expected === state && Date.now() - at < STATE_TTL_MS;
  } catch {
    return false;
  }
}

const TICKET_KEY = "voxa.signin.ticket";

/** Keeps a ticket that came with the right state, for `/app/ticket` to take once. */
export function keepTicket(ticket: string): void {
  sessionStorage.setItem(TICKET_KEY, ticket);
}

/**
 * The ticket `keepTicket` kept, once. A link to `/app/ticket` from elsewhere
 * finds nothing here, so it cannot sign anybody in to another account.
 */
export function takeTicket(): string | null {
  const ticket = sessionStorage.getItem(TICKET_KEY);
  sessionStorage.removeItem(TICKET_KEY);
  return ticket;
}

/** The link Chrome follows to give the ticket to this app, and to no other. */
export function handOffUrl(ticket: string, state: string): string {
  const query = new URLSearchParams({ ticket, state }).toString();
  return `intent://signin?${query}#Intent;scheme=${APP_SCHEME};package=${APP_PACKAGE};end`;
}
