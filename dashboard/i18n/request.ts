/**
 * Per-request locale for next-intl.
 *
 * The locale lives in a cookie, not the URL: links stay the same in both
 * languages. English unless the user chose otherwise: the inside of the older
 * pages is English only, so guessing Hindi from the browser would surprise.
 */

import { cookies } from "next/headers";
import { getRequestConfig } from "next-intl/server";

import en from "@/messages/en.json";
import hi from "@/messages/hi.json";

import { DEFAULT_LOCALE, LOCALE_COOKIE, isLocale, type Locale } from "./locales";

// Typed against English, so a missing Hindi message fails the type check.
const MESSAGES: Record<Locale, typeof en> = { en, hi };

export default getRequestConfig(async () => {
  const chosen = (await cookies()).get(LOCALE_COOKIE)?.value;
  const locale = isLocale(chosen) ? chosen : DEFAULT_LOCALE;
  return { locale, messages: MESSAGES[locale], timeZone: "Asia/Kolkata" };
});
