"use client";

/**
 * UI primitives.
 *
 * One file rather than a folder of one-component modules: these are small,
 * always used together, and keeping them co-located makes the design system
 * easy to read in one pass.
 */

import { ChevronDown, CircleAlert, Loader2, X } from "lucide-react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import {
  createContext,
  useContext,
  useId,
  useState,
  type ChangeEvent,
  type ReactNode,
} from "react";

import { useDialog } from "@/lib/useDialog";

export function cx(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(" ");
}

/* ------------------------------------------------------------------ */
/*  Surfaces                                                           */
/* ------------------------------------------------------------------ */

export function Card({
  children,
  className,
  padded = true,
}: {
  children: ReactNode;
  className?: string;
  padded?: boolean;
}) {
  return (
    <div
      className={cx(
        "ui-card min-w-0 rounded-xl border bg-[var(--surface-1)] shadow-[0_1px_2px_rgba(0,0,0,0.35)]",
        padded && "p-5",
        className,
      )}
    >
      {children}
    </div>
  );
}

export function CardHeader({
  title,
  subtitle,
  action,
  icon,
}: {
  title: ReactNode;
  subtitle?: ReactNode;
  action?: ReactNode;
  icon?: ReactNode;
}) {
  return (
    <div className="mb-4 flex items-start justify-between gap-4">
      <div className="flex items-start gap-3 min-w-0">
        {icon && <div className="mt-0.5 text-[var(--text-dim)] shrink-0">{icon}</div>}
        <div className="min-w-0">
          <h3 className="text-sm font-semibold tracking-tight truncate">{title}</h3>
          {subtitle && (
            <p className="mt-0.5 text-xs text-[var(--text-muted)] leading-relaxed">{subtitle}</p>
          )}
        </div>
      </div>
      {action && <div className="shrink-0">{action}</div>}
    </div>
  );
}

export function SectionTitle({ children, hint }: { children: ReactNode; hint?: string }) {
  return (
    <div className="mb-3 mt-1">
      <h4 className="text-[11px] font-semibold uppercase tracking-[0.13em] text-[var(--text-dim)]">
        {children}
      </h4>
      {hint && <p className="mt-1 text-xs text-[var(--text-muted)]">{hint}</p>}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Buttons                                                            */
/* ------------------------------------------------------------------ */

type Variant = "primary" | "secondary" | "ghost" | "danger" | "success";

const VARIANTS: Record<Variant, string> = {
  primary:
    "bg-[var(--accent)] text-white hover:bg-[var(--accent-hover)] border-transparent shadow-sm",
  secondary:
    "bg-[var(--surface-3)] text-[var(--text)] hover:bg-[var(--border-strong)] border-[var(--border-strong)]",
  ghost: "bg-transparent text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-2)] border-transparent",
  danger: "bg-[var(--danger-soft)] text-[var(--danger)] hover:bg-[rgba(248,113,113,0.22)] border-[rgba(248,113,113,0.3)]",
  success: "bg-[var(--ok-soft)] text-[var(--ok)] hover:bg-[rgba(52,211,153,0.22)] border-[rgba(52,211,153,0.3)]",
};

type Size = "sm" | "md";

const buttonClass = (variant: Variant, size: Size, className?: string) =>
  cx(
    `ui-btn ui-btn-${variant} inline-flex items-center justify-center gap-1.5 rounded-lg border font-medium whitespace-nowrap`,
    "transition-colors duration-150 disabled:opacity-45 disabled:cursor-not-allowed",
    size === "sm" ? "px-2.5 py-1.5 text-xs" : "px-3.5 py-2 text-sm",
    VARIANTS[variant],
    className,
  );

/** A link that looks like a button. Never nest a `Button` in a `Link`: that is
 *  two tab stops and two roles for one action. */
export function ButtonLink({
  href,
  children,
  variant = "secondary",
  size = "md",
  className,
}: {
  href: string;
  children: ReactNode;
  variant?: Variant;
  size?: Size;
  className?: string;
}) {
  return (
    <Link href={href} className={buttonClass(variant, size, className)}>
      {children}
    </Link>
  );
}

export function Button({
  children,
  onClick,
  variant = "secondary",
  size = "md",
  disabled,
  loading,
  type = "button",
  className,
  title,
}: {
  children: ReactNode;
  onClick?: () => void;
  variant?: Variant;
  size?: Size;
  disabled?: boolean;
  loading?: boolean;
  type?: "button" | "submit";
  className?: string;
  title?: string;
}) {
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled || loading}
      title={title}
      aria-label={title}
      aria-busy={loading || undefined}
      className={buttonClass(variant, size, className)}
    >
      {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
      {children}
    </button>
  );
}

/* ------------------------------------------------------------------ */
/*  Status                                                             */
/* ------------------------------------------------------------------ */

export type Tone = "neutral" | "ok" | "warn" | "danger" | "info" | "accent";

const TONES: Record<Tone, string> = {
  neutral: "bg-[var(--surface-3)] text-[var(--text-muted)] border-[var(--border-strong)]",
  ok: "bg-[var(--ok-soft)] text-[var(--ok)] border-[rgba(52,211,153,0.26)]",
  warn: "bg-[var(--warn-soft)] text-[var(--warn)] border-[rgba(251,191,36,0.26)]",
  danger: "bg-[var(--danger-soft)] text-[var(--danger)] border-[rgba(248,113,113,0.26)]",
  info: "bg-[var(--info-soft)] text-[var(--info)] border-[rgba(56,189,248,0.26)]",
  accent: "bg-[var(--accent-soft)] text-[#a5a8ff] border-[rgba(99,102,241,0.3)]",
};

export function Badge({
  children,
  tone = "neutral",
  className,
}: {
  children: ReactNode;
  tone?: Tone;
  className?: string;
}) {
  return (
    <span
      className={cx(
        "ui-badge inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] font-medium whitespace-nowrap",
        `ui-tone-${tone}`,
        TONES[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

export function Dot({ tone = "neutral", pulse }: { tone?: Tone; pulse?: boolean }) {
  const colour = {
    neutral: "text-[var(--text-dim)]",
    ok: "text-[var(--ok)]",
    warn: "text-[var(--warn)]",
    danger: "text-[var(--danger)]",
    info: "text-[var(--info)]",
    accent: "text-[var(--accent)]",
  }[tone];

  return (
    <span className={cx("relative inline-flex h-2 w-2 shrink-0", colour)}>
      {pulse && <span className="pulse-ring absolute inset-0" />}
      <span className="relative h-2 w-2 rounded-full bg-current" />
    </span>
  );
}

/* ------------------------------------------------------------------ */
/*  Form controls                                                      */
/* ------------------------------------------------------------------ */

const FIELD =
  "ui-field w-full rounded-lg border bg-[var(--surface-2)] px-3 py-2 text-sm text-[var(--text)] " +
  "transition-colors placeholder:text-[var(--text-dim)] " +
  "focus:border-[var(--accent)] focus:outline-none focus:ring-1 focus:ring-[var(--accent)]";

/** Ties a `Field`'s label, hint and error to the control inside it. */
const FieldContext = createContext<{
  id: string;
  describedBy?: string;
  invalid?: boolean;
  required?: boolean;
} | null>(null);

/** Accessibility attributes for a control, from its `Field` or a bare label. */
function useControl(label?: string) {
  const field = useContext(FieldContext);
  return field
    ? {
        id: field.id,
        "aria-describedby": field.describedBy,
        "aria-invalid": field.invalid || undefined,
        "aria-required": field.required || undefined,
      }
    : { "aria-label": label };
}

export function Field({
  label,
  hint,
  error,
  children,
  required,
}: {
  label?: string;
  hint?: string;
  error?: string;
  children: ReactNode;
  required?: boolean;
}) {
  const id = useId();
  const noteId = `${id}-note`;
  const context = {
    id,
    describedBy: error || hint ? noteId : undefined,
    invalid: Boolean(error),
    required,
  };
  return (
    <div className="space-y-1.5">
      {label && (
        <label htmlFor={id} className="block text-xs font-medium text-[var(--text-muted)]">
          {label}
          {required && <span className="ml-0.5 text-[var(--danger)]">*</span>}
        </label>
      )}
      <FieldContext value={context}>{children}</FieldContext>
      {error ? (
        <p id={noteId} className="text-xs text-[var(--danger)]">
          {error}
        </p>
      ) : (
        hint && <p id={noteId} className="text-xs text-[var(--text-dim)] leading-relaxed">{hint}</p>
      )}
    </div>
  );
}

export function Input({
  value,
  onChange,
  placeholder,
  type = "text",
  disabled,
  className,
  dir,
  onKeyDown,
  label,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  type?: string;
  disabled?: boolean;
  className?: string;
  dir?: "ltr" | "rtl";
  onKeyDown?: (e: React.KeyboardEvent) => void;
  /** Accessible name when the input is not inside a `Field`. */
  label?: string;
}) {
  const control = useControl(label ?? placeholder);
  return (
    <input
      {...control}
      type={type}
      value={value}
      dir={dir}
      disabled={disabled}
      placeholder={placeholder}
      onKeyDown={onKeyDown}
      onChange={(e: ChangeEvent<HTMLInputElement>) => onChange(e.target.value)}
      className={cx(FIELD, className)}
    />
  );
}

export function Textarea({
  value,
  onChange,
  placeholder,
  rows = 4,
  dir,
  className,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  rows?: number;
  dir?: "ltr" | "rtl";
  className?: string;
}) {
  const control = useControl(placeholder);
  return (
    <textarea
      {...control}
      value={value}
      rows={rows}
      dir={dir}
      placeholder={placeholder}
      onChange={(e) => onChange(e.target.value)}
      className={cx(FIELD, "resize-y leading-relaxed", className)}
    />
  );
}

export function Select({
  value,
  onChange,
  options,
  placeholder,
  disabled,
  className,
  label,
}: {
  value: string;
  onChange: (value: string) => void;
  options: Array<{ value: string; label: string; group?: string }>;
  placeholder?: string;
  disabled?: boolean;
  className?: string;
  /** Accessible name when the select is not inside a `Field`. */
  label?: string;
}) {
  const control = useControl(label ?? placeholder);
  const groups = options.reduce<Record<string, typeof options>>((acc, option) => {
    const key = option.group ?? "";
    (acc[key] ||= []).push(option);
    return acc;
  }, {});
  const grouped = Object.keys(groups).some(Boolean);

  return (
    <div className="relative">
      <select
        {...control}
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        className={cx(FIELD, "appearance-none pr-9 cursor-pointer", className)}
      >
        {placeholder && <option value="">{placeholder}</option>}
        {grouped
          ? Object.entries(groups).map(([group, items]) => (
              <optgroup key={group} label={group || "Other"}>
                {items.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </optgroup>
            ))
          : options.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
      </select>
      <ChevronDown className="pointer-events-none absolute right-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--text-dim)]" />
    </div>
  );
}

export function Slider({
  value,
  onChange,
  min,
  max,
  step = 0.01,
  format,
  leftLabel,
  rightLabel,
}: {
  value: number;
  onChange: (value: number) => void;
  min: number;
  max: number;
  step?: number;
  format?: (value: number) => string;
  leftLabel?: string;
  rightLabel?: string;
}) {
  const control = useControl(leftLabel);
  const percent = ((value - min) / (max - min)) * 100;

  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-3">
        <input
          {...control}
          type="range"
          min={min}
          max={max}
          step={step}
          value={value}
          onChange={(e) => onChange(Number(e.target.value))}
          className="h-1.5 flex-1 cursor-pointer appearance-none rounded-full
            [&::-webkit-slider-thumb]:h-3.5 [&::-webkit-slider-thumb]:w-3.5
            [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:rounded-full
            [&::-webkit-slider-thumb]:bg-white [&::-webkit-slider-thumb]:shadow
            [&::-moz-range-thumb]:h-3.5 [&::-moz-range-thumb]:w-3.5
            [&::-moz-range-thumb]:rounded-full [&::-moz-range-thumb]:border-0
            [&::-moz-range-thumb]:bg-white"
          style={{
            background: `linear-gradient(to right, var(--accent) ${percent}%, var(--surface-3) ${percent}%)`,
          }}
        />
        <span className="w-14 shrink-0 text-right font-mono text-xs text-[var(--text-muted)] tabular-nums">
          {format ? format(value) : value.toFixed(2)}
        </span>
      </div>
      {(leftLabel || rightLabel) && (
        <div className="flex justify-between text-[10px] text-[var(--text-dim)]">
          <span>{leftLabel}</span>
          <span>{rightLabel}</span>
        </div>
      )}
    </div>
  );
}

export function Toggle({
  checked,
  onChange,
  label,
  hint,
}: {
  checked: boolean;
  onChange: (value: boolean) => void;
  label: string;
  hint?: string;
}) {
  const id = useId();
  return (
    <div className="flex items-start justify-between gap-4 py-1">
      <div className="min-w-0">
        <label htmlFor={id} className="block text-sm cursor-pointer select-none">
          {label}
        </label>
        {hint && <p className="mt-0.5 text-xs text-[var(--text-dim)] leading-relaxed">{hint}</p>}
      </div>
      <button
        id={id}
        type="button"
        role="switch"
        aria-checked={checked}
        onClick={() => onChange(!checked)}
        className={cx(
          "relative mt-0.5 h-5 w-9 shrink-0 rounded-full transition-colors",
          checked ? "bg-[var(--accent)]" : "bg-[var(--surface-3)]",
        )}
      >
        <span
          className={cx(
            "absolute left-0 top-0.5 h-4 w-4 rounded-full bg-white transition-transform",
            checked ? "translate-x-4.5" : "translate-x-0.5",
          )}
        />
      </button>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Tabs                                                               */
/* ------------------------------------------------------------------ */

export function Tabs({
  tabs,
  active,
  onChange,
}: {
  tabs: Array<{ id: string; label: string; badge?: ReactNode }>;
  active: string;
  onChange: (id: string) => void;
}) {
  return (
    <div className="ui-tabs flex gap-1 overflow-x-auto border-b pb-px">
      {tabs.map((tab) => (
        <button
          key={tab.id}
          type="button"
          aria-pressed={active === tab.id}
          onClick={() => onChange(tab.id)}
          className={cx(
            "relative whitespace-nowrap px-3 py-2 text-sm font-medium transition-colors",
            active === tab.id
              ? "text-[var(--text)]"
              : "text-[var(--text-dim)] hover:text-[var(--text-muted)]",
          )}
        >
          <span className="flex items-center gap-1.5">
            {tab.label}
            {tab.badge}
          </span>
          {active === tab.id && (
            <span className="absolute inset-x-2 -bottom-px h-0.5 rounded-full bg-[var(--accent)]" />
          )}
        </button>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Modal                                                              */
/* ------------------------------------------------------------------ */

export function Modal({
  open,
  onClose,
  title,
  children,
  footer,
  width = "max-w-lg",
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  children: ReactNode;
  footer?: ReactNode;
  width?: string;
}) {
  const ref = useDialog<HTMLDivElement>(open, onClose);
  const titleId = useId();

  if (!open) return null;

  return (
    <div className="ui-modal-wrap fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="ui-scrim absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />
      <div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        className={cx(
          "ui-modal fade-up relative w-full rounded-xl border bg-[var(--surface-1)] shadow-2xl",
          width,
        )}
      >
        <div className="flex items-center justify-between border-b px-5 py-3.5">
          <h2 id={titleId} className="text-sm font-semibold">
            {title}
          </h2>
          <button
            type="button"
            onClick={onClose}
            className="rounded-md p-1 text-[var(--text-dim)] transition-colors hover:bg-[var(--surface-3)] hover:text-[var(--text)]"
            aria-label="Close"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="max-h-[70vh] overflow-y-auto px-5 py-4">{children}</div>
        {footer && <div className="flex justify-end gap-2 border-t px-5 py-3.5">{footer}</div>}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Toasts                                                             */
/* ------------------------------------------------------------------ */

type Toast = { id: number; message: string; tone: Tone };
const ToastContext = createContext<(message: string, tone?: Tone) => void>(() => {});

export function useToast() {
  return useContext(ToastContext);
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);

  const push = (message: string, tone: Tone = "neutral") => {
    const id = Date.now() + Math.random();
    setToasts((current) => [...current, { id, message, tone }]);
    setTimeout(() => setToasts((current) => current.filter((t) => t.id !== id)), 4500);
  };

  return (
    <ToastContext.Provider value={push}>
      {children}
      <div
        role="status"
        aria-live="polite"
        className="ui-toasts pointer-events-none fixed bottom-5 right-0 z-[60] sm:right-5 flex w-full max-w-full flex-col gap-2 px-4 sm:max-w-sm sm:px-0"
      >
        {toasts.map((toast) => (
          <div
            key={toast.id}
            className={cx(
              "ui-toast fade-up pointer-events-auto rounded-lg border px-4 py-2.5 text-sm shadow-lg backdrop-blur",
              TONES[toast.tone],
            )}
          >
            {toast.message}
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

/* ------------------------------------------------------------------ */
/*  States                                                             */
/* ------------------------------------------------------------------ */

export function EmptyState({
  icon,
  title,
  description,
  action,
}: {
  icon?: ReactNode;
  title: string;
  description?: string;
  action?: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center justify-center gap-3 px-6 py-14 text-center">
      {icon && <div className="text-[var(--text-dim)]">{icon}</div>}
      <div>
        <p className="text-sm font-medium">{title}</p>
        {description && (
          <p className="mx-auto mt-1 max-w-md text-xs text-[var(--text-muted)] leading-relaxed">
            {description}
          </p>
        )}
      </div>
      {action}
    </div>
  );
}

/** A request failed. Say so and offer a retry, never an empty list. */
export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
  const t = useTranslations("common");
  return (
    <div role="alert">
      <EmptyState
        icon={<CircleAlert className="h-7 w-7 text-[var(--danger)]" />}
        title={t("loadFailed")}
        description={message}
        action={onRetry && <Button onClick={onRetry}>{t("retry")}</Button>}
      />
    </div>
  );
}

export function Skeleton({ className }: { className?: string }) {
  return <div className={cx("skeleton rounded-md", className)} />;
}

export function Spinner({ className }: { className?: string }) {
  return <Loader2 className={cx("h-4 w-4 animate-spin text-[var(--text-dim)]", className)} />;
}
