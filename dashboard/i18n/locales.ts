/** Interface languages. Agents speak many more; this is only the dashboard. */
export const LOCALES = ["en", "hi"] as const;
export type Locale = (typeof LOCALES)[number];

export const DEFAULT_LOCALE: Locale = "en";
export const LOCALE_COOKIE = "voxa-locale";

/** Each language in its own script, so it can be found by someone lost in the other. */
export const LOCALE_NAMES: Record<Locale, string> = { en: "English", hi: "हिन्दी" };

export function isLocale(value: string | undefined): value is Locale {
  return LOCALES.includes(value as Locale);
}
