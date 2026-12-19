"use client";

/** The form for a service that needs details, and what it shows once afterwards. */

import { Copy, Plus, Trash2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { Button, Field, Input, Modal, Select, Spinner, Toggle, useToast } from "@/components/ui";
import type { Account, Connected, Connector } from "@/features/p2.api";

import { useNames } from "./names";

type Param = { name: string; type: string; description: string; required: boolean };

const SECRET = new Set(["key_secret", "webhook_secret"]);

export function ConnectDialog({
  connector,
  busy,
  onClose,
  onSubmit,
}: {
  connector: Connector;
  busy: boolean;
  onClose: () => void;
  onSubmit: (fields: Record<string, unknown>) => void;
}) {
  const t = useTranslations("p2");
  const { text } = useNames();
  const [values, setValues] = useState<Record<string, unknown>>({});
  const set = (name: string, value: unknown) => setValues((v) => ({ ...v, [name]: value }));

  const required = connector.connect_schema.required ?? [];
  const fields = Object.entries(connector.connect_schema.properties ?? {});
  const missing = required.some((name) => !values[name]);

  const submit = () => {
    // Left empty means not given, not an empty value.
    const given = Object.entries(values).filter(([, v]) =>
      Array.isArray(v) ? v.length > 0 : v !== "" && v !== undefined,
    );
    onSubmit(
      Object.fromEntries(given.map(([k, v]) => [k, typeof v === "string" ? v.trim() : v])),
    );
  };

  return (
    <Modal
      open
      onClose={onClose}
      title={t("form.title", { name: connector.name })}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {t("cancel")}
          </Button>
          <Button variant="primary" onClick={submit} loading={busy} disabled={missing}>
            {t("connect")}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {connector.auth_kind === "platform" && (
          <p className="text-xs leading-relaxed text-[var(--text-muted)]">
            {connector.configured ? t("form.ownKeysOptional") : t("form.ownKeysNeeded")}
          </p>
        )}
        {fields.map(([name, schema]) => {
          const label = text(`fields.${name}.label`, name);
          const hint = text(`fields.${name}.hint`, schema.description ?? "");
          if (schema.type === "boolean") {
            return (
              <Toggle
                key={name}
                label={label}
                hint={hint}
                checked={values[name] === true}
                onChange={(v) => set(name, v)}
              />
            );
          }
          if (schema.type === "array") {
            return (
              <Params
                key={name}
                params={(values[name] as Param[] | undefined) ?? []}
                onChange={(v) => set(name, v)}
              />
            );
          }
          const value = (values[name] as string | undefined) ?? "";
          return (
            <Field key={name} label={label} hint={hint} required={required.includes(name)}>
              {schema.enum ? (
                <Select
                  value={value}
                  onChange={(v) => set(name, v)}
                  placeholder={t("form.choose")}
                  options={schema.enum.map((v) => ({ value: v, label: text(`tiers.${v}`, v) }))}
                />
              ) : (
                <Input
                  value={value}
                  onChange={(v) => set(name, v)}
                  type={SECRET.has(name) ? "password" : "text"}
                />
              )}
            </Field>
          );
        })}
      </div>
    </Modal>
  );
}

/** What the assistant has to find out before it calls a webhook. */
function Params({ params, onChange }: { params: Param[]; onChange: (params: Param[]) => void }) {
  const t = useTranslations("p2.params");
  const edit = (index: number, change: Partial<Param>) =>
    onChange(params.map((p, i) => (i === index ? { ...p, ...change } : p)));

  return (
    <div className="space-y-2">
      <p className="text-xs font-medium text-[var(--text-muted)]">{t("title")}</p>
      <p className="text-xs leading-relaxed text-[var(--text-dim)]">{t("hint")}</p>
      {params.map((param, index) => (
        <div key={index} className="space-y-2 rounded-lg border p-3">
          <div className="flex gap-2">
            <Input value={param.name} onChange={(v) => edit(index, { name: v })} placeholder={t("name")} />
            <Select
              label={t("type")}
              value={param.type}
              onChange={(v) => edit(index, { type: v })}
              options={(["string", "number", "integer", "boolean"] as const).map((v) => ({
                value: v,
                label: t(`types.${v}`),
              }))}
            />
            <Button
              variant="ghost"
              title={t("remove")}
              onClick={() => onChange(params.filter((_, i) => i !== index))}
            >
              <Trash2 className="h-4 w-4" />
            </Button>
          </div>
          <Input
            value={param.description}
            onChange={(v) => edit(index, { description: v })}
            placeholder={t("description")}
          />
          <Toggle
            label={t("required")}
            checked={param.required}
            onChange={(v) => edit(index, { required: v })}
          />
        </div>
      ))}
      {params.length < 10 && (
        <Button
          size="sm"
          onClick={() =>
            onChange([...params, { name: "", type: "string", description: "", required: true }])
          }
        >
          <Plus className="h-3.5 w-3.5" /> {t("add")}
        </Button>
      )}
    </div>
  );
}

/** A Telegram link or a signing secret. The API gives it once and never again. */
export function ShowOnce({
  connector,
  made,
  account,
  onClose,
}: {
  connector: Connector;
  made: Connected;
  /** The same account as it is now. */
  account: Account | undefined;
  onClose: () => void;
}) {
  const t = useTranslations("p2.once");
  const toast = useToast();
  const { link, ...secrets } = made.show_once;
  const done = account?.status === "connected";

  const copy = (value: string) =>
    navigator.clipboard.writeText(value).then(
      () => toast(t("copied"), "ok"),
      () => toast(t("copyFailed"), "danger"),
    );

  return (
    <Modal
      open
      onClose={onClose}
      title={connector.name}
      footer={<Button onClick={onClose}>{t("close")}</Button>}
    >
      <div className="space-y-4 text-sm">
        {link?.startsWith("https://") &&
          (done ? (
            <p role="status" className="text-[var(--ok)]">
              {t("linked")}
            </p>
          ) : (
            <>
              <p className="leading-relaxed text-[var(--text-muted)]">{t("telegram")}</p>
              <a
                href={link}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex rounded-lg bg-[var(--accent)] px-3.5 py-2 font-medium text-white hover:bg-[var(--accent-hover)]"
              >
                {t("openTelegram")}
              </a>
              <p role="status" className="flex items-center gap-2 text-xs text-[var(--text-dim)]">
                <Spinner /> {t("waiting")}
              </p>
            </>
          ))}
        {Object.entries(secrets).map(([name, value]) => (
          <div key={name} className="space-y-2">
            <p className="leading-relaxed text-[var(--text-muted)]">{t("secret")}</p>
            <div className="flex items-center gap-2">
              <code className="min-w-0 flex-1 break-all rounded-lg border bg-[var(--surface-2)] px-3 py-2 text-xs">
                {value}
              </code>
              <Button title={t("copy")} onClick={() => copy(value)}>
                <Copy className="h-4 w-4" />
              </Button>
            </div>
          </div>
        ))}
      </div>
    </Modal>
  );
}
