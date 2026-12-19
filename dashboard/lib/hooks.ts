"use client";

/** Small data-fetching hooks. */

import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "./api";

export interface AsyncState<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  /** The API's machine-readable reason for the error, when it gives one. */
  code: string | null;
  /** The API answered 501: the feature is not built yet. Not a failure. */
  notBuilt: boolean;
  reload: () => void;
}

/**
 * Fetch once (plus optional polling), with the usual loading/error states.
 *
 * `deps` controls refetching. The fetcher is held in a ref so callers can pass
 * an inline arrow function without causing an infinite refetch loop — the most
 * common way a hook like this goes wrong.
 */
export function useAsync<T>(
  fetcher: () => Promise<T>,
  deps: unknown[] = [],
  options: { pollMs?: number } = {},
): AsyncState<T> {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [code, setCode] = useState<string | null>(null);
  const [notBuilt, setNotBuilt] = useState(false);
  const [nonce, setNonce] = useState(0);

  const fetcherRef = useRef(fetcher);
  // Declared first, so it has run by the time the effect below fetches.
  useEffect(() => {
    fetcherRef.current = fetcher;
  });

  useEffect(() => {
    let cancelled = false;

    const run = async (showSpinner: boolean) => {
      if (showSpinner) setLoading(true);
      try {
        const result = await fetcherRef.current();
        if (!cancelled) {
          setData(result);
          setError(null);
          setCode(null);
          setNotBuilt(false);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : String(err));
          setCode(err instanceof ApiError ? err.code : null);
          setNotBuilt(err instanceof ApiError && err.status === 501);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    run(true);

    if (options.pollMs) {
      // Polls refresh silently - flashing a spinner every few seconds makes a
      // live dashboard feel broken.
      const timer = setInterval(() => run(false), options.pollMs);
      return () => {
        cancelled = true;
        clearInterval(timer);
      };
    }

    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, nonce, options.pollMs]);

  const reload = useCallback(() => setNonce((n) => n + 1), []);

  return { data, loading, error, code, notBuilt, reload };
}

/** Debounce a rapidly-changing value (search inputs). */
export function useDebounced<T>(value: T, delayMs = 300): T {
  const [debounced, setDebounced] = useState(value);

  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);

  return debounced;
}
