/**
 * Per-request locale for next-intl.
 *
 * The locale lives in a cookie, not the URL: links stay the same in both
 * languages. English unless the user chose otherwise: the inside of the older
 * pages is English only, so guessing Hindi from the browser would surprise.
 */

import { cookies } from "next/headers";
import { getRequestConfig } from "next-intl/server";

import { MESSAGES } from "@/messages";

import { DEFAULT_LOCALE, LOCALE_COOKIE, isLocale } from "./locales";

export default getRequestConfig(async () => {
  const chosen = (await cookies()).get(LOCALE_COOKIE)?.value;
  const locale = isLocale(chosen) ? chosen : DEFAULT_LOCALE;
  return { locale, messages: MESSAGES[locale], timeZone: "Asia/Kolkata" };
});
