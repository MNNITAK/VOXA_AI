import { Phone } from "lucide-react";
import { useTranslations } from "next-intl";

import { cx } from "@/components/ui";

/** "+91 numbers only in this beta", wherever a phone number matters. */
export function BetaNumberNotice({ className }: { className?: string }) {
  const t = useTranslations("beta");
  return (
    <p
      className={cx(
        "flex items-start gap-2 rounded-lg border border-[rgba(56,189,248,0.26)] bg-[var(--info-soft)] px-3 py-2 text-xs leading-relaxed text-[var(--text-muted)]",
        className,
      )}
    >
      <Phone aria-hidden className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--info)]" />
      <span>
        <strong className="font-medium text-[var(--text)]">{t("numbersTitle")}.</strong>{" "}
        {t("numbersBody")}
      </span>
    </p>
  );
}

/** Whether any typed number is clearly outside India. Advice only: the API decides. */
export function isForeign(numbers: string): boolean {
  return numbers
    .split(/[\n,]/)
    .map((n) => n.replace(/[\s()-]/g, ""))
    .some((n) => n.startsWith("+") && n.length > 3 && !n.startsWith("+91"));
}
