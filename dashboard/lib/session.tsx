"use client";

/**
 * Who is signed in, from `GET /me`.
 *
 * This only decides what is drawn and which admin requests are sent; the API
 * enforces admin access itself.
 */

import { createContext, useContext, type ReactNode } from "react";

import { api } from "./api";
import { useAsync } from "./hooks";
import type { Me } from "./types";

interface Session {
  me: Me | null;
  isAdmin: boolean;
  /** False until `GET /me` has answered or failed. */
  settled: boolean;
  error: string | null;
  /** Why the API refused, e.g. `signup_closed`. */
  code: string | null;
  reload: () => void;
}

const SessionContext = createContext<Session>({
  me: null,
  isAdmin: false,
  settled: false,
  error: null,
  code: null,
  reload: () => {},
});

export const useSession = () => useContext(SessionContext);

export function SessionProvider({ children }: { children: ReactNode }) {
  const { data: me, loading, error, code, reload } = useAsync(() => api.me(), []);

  return (
    <SessionContext
      value={{
        me,
        isAdmin: me?.is_platform_admin ?? false,
        settled: !loading,
        error: me ? null : error,
        code: me ? null : code,
        reload,
      }}
    >
      {children}
    </SessionContext>
  );
}
