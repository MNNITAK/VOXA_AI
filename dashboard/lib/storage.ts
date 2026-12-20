"use client";

import { useCallback, useSyncExternalStore } from "react";

const CHANGED = "voxa:storage";

function subscribe(notify: () => void) {
  window.addEventListener(CHANGED, notify);
  window.addEventListener("storage", notify);
  return () => {
    window.removeEventListener(CHANGED, notify);
    window.removeEventListener("storage", notify);
  };
}

/**
 * A string kept in localStorage: small per-browser interface state only.
 *
 * Returns `null` on the server and during hydration, so the first client render
 * matches the server's.
 */
export function useStored(key: string): [string | null, (value: string) => void] {
  const value = useSyncExternalStore(
    subscribe,
    () => {
      try {
        return window.localStorage.getItem(key);
      } catch {
        return null; // storage blocked by the browser
      }
    },
    () => null,
  );

  const store = useCallback(
    (next: string) => {
      try {
        window.localStorage.setItem(key, next);
      } catch {
        // Not worth an error: the choice just is not remembered.
      }
      window.dispatchEvent(new Event(CHANGED));
    },
    [key],
  );

  return [value, store];
}
