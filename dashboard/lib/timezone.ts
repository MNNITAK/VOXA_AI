"use client";

import { useSyncExternalStore } from "react";

/** Chrome still reports India by the zone's old name. */
function browserZone(): string | null {
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  return zone === "Asia/Calcutta" ? "Asia/Kolkata" : zone || null;
}

const never = () => () => {};

/**
 * The browser's IANA time zone, e.g. `Asia/Kolkata`. Every time in the
 * dashboard is shown and entered in this zone. `null` until hydrated: the
 * server cannot know it.
 */
export function useTimeZone(): string | null {
  return useSyncExternalStore(
    never,
    browserZone,
    () => null,
  );
}

/** `Asia/Kolkata` → `Asia/Kolkata (GMT+5:30)`. */
export function zoneLabel(timeZone: string): string {
  const offset = new Intl.DateTimeFormat("en", { timeZone, timeZoneName: "shortOffset" })
    .formatToParts(new Date())
    .find((part) => part.type === "timeZoneName")?.value;
  return offset ? `${timeZone} (${offset})` : timeZone;
}
