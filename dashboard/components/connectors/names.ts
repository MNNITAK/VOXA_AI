"use client";

import { useTranslations } from "next-intl";

import type { Connector, Tool } from "@/features/p2.api";

/**
 * Names in the reader's language, or the API's English for a service or tool
 * that has no translation yet. Tool names hold a dot, which message keys cannot.
 */
export function useNames() {
  const t = useTranslations("p2");
  const text = (key: string, fallback: string) => {
    const known = key as Parameters<typeof t.has>[0];
    return t.has(known) ? (t as unknown as (key: string) => string)(key) : fallback;
  };
  const tool = (name: string) =>
    text(
      `tools.${name.replaceAll(".", "_")}`,
      name.startsWith("webhook.") ? name.slice(8).replaceAll("_", " ") : name,
    );

  return {
    text,
    tool,
    about: (connector: Connector) => text(`about.${connector.id}`, connector.description),
    /** The owner's own words for a webhook; the tool's name says enough for the rest. */
    detail: (item: Tool) => (item.name.startsWith("webhook.") ? item.description : null),
    /** `google:gcal,gmail` is one sign-in for several services. */
    service: (id: string, all: Connector[]) =>
      id
        .replace(/^google:/, "")
        .split(",")
        .map((part) => all.find((c) => c.id === part)?.name ?? part)
        .join(", "),
  };
}
