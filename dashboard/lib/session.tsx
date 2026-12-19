"use client";

/**
 * Who is signed in. `GET /me` is the source.
 *
 * Until the API has it (501) the only people known to be admins are local
 * developers on an API with sign-in switched off, where every request is served
 * as the operator. This only decides what is drawn and which admin requests are
 * sent; the API enforces admin access itself.
 */

import { createContext, useContext, type ReactNode } from "react";

import { api } from "./api";
import { useAsync } from "./hooks";
import type { Me, SystemHealth } from "./types";

interface Session {
  me: Me | null;
  health: SystemHealth | null;
  isAdmin: boolean;
  /** False until it is known whether this is an admin. */
  settled: boolean;
  /** Why that could not be found out. */
  error: string | null;
  reload: () => void;
}

const SessionContext = createContext<Session>({
  me: null,
  health: null,
  isAdmin: false,
  settled: false,
  error: null,
  reload: () => {},
});

export const useSession = () => useContext(SessionContext);

export function SessionProvider({ children }: { children: ReactNode }) {
  const me = useAsync(() => api.me(), []);
  const health = useAsync(() => api.meta.health(), []);

  const source = me.notBuilt ? health : me;
  const value: Session = {
    me: me.data,
    health: health.data,
    isAdmin: me.data
      ? me.data.is_platform_admin
      : me.notBuilt && health.data?.auth_mode === "none",
    settled: !me.loading && !source.loading,
    error: source.data ? null : source.error,
    reload: () => {
      me.reload();
      health.reload();
    },
  };

  return <SessionContext value={value}>{children}</SessionContext>;
}
