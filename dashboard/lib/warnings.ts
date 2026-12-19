import type { ServiceWarning } from "./types";

const KNOWN = [
  "stt_no_key",
  "stt_backup_needs_key",
  "stt_backup_not_for_language",
  "stt_backup_off",
] as const;

type Key = (typeof KNOWN)[number] | "unknown";

/**
 * The warnings in words: ``t`` is ``useTranslations("warnings")``. The API may be
 * older or newer than this page, so there may be none, or codes we do not know.
 */
export function warningTexts(
  t: (key: Key, values: { provider: string; language: string }) => string,
  warnings: ServiceWarning[] | null | undefined,
): string[] {
  const texts = (warnings ?? []).map((warning) =>
    t(KNOWN.find((code) => code === warning?.code) ?? "unknown", {
      provider: warning?.provider ?? "",
      language: warning?.language ?? "",
    }),
  );
  return [...new Set(texts)];
}
