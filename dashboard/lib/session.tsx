"use client";

/**
 * Who is signed in, as far as the shell needs to know.
 *
 * `GET /me` is the source. Until it exists (501) the only people known to be
 * admins are local developers on an API with sign-in switched off, where every
 * request is served as the operator. This only decides which links are drawn;
 * the API enforces admin access itself.
 */

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

import { api } from "./api";
import type { Me, SystemHealth } from "./types";

interface Session {
  me: Me | null;
  health: SystemHealth | null;
  isAdmin: boolean;
}

const SessionContext = createContext<Session>({ me: null, health: null, isAdmin: false });

export const useSession = () => useContext(SessionContext);

export function SessionProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [health, setHealth] = useState<SystemHealth | null>(null);

  useEffect(() => {
    let cancelled = false;
    api.me
      .get()
      .then((value) => !cancelled && setMe(value))
      .catch(() => {});
    api.meta
      .health()
      .then((value) => !cancelled && setHealth(value))
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  const isAdmin = me ? Boolean(me.user?.is_platform_admin) : health?.auth_mode === "none";

  return <SessionContext value={{ me, health, isAdmin }}>{children}</SessionContext>;
}
