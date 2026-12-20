"use client";

/** Every available service: whether it is connected, and connecting or removing it. */

import { useTranslations } from "next-intl";
import { useEffect, useState, type ReactNode } from "react";

import { Badge, Button, Card, CardHeader, Modal, useToast, type Tone } from "@/components/ui";
import { connectors as api, type Account, type Connected, type Connector } from "@/features/p2.api";

import { ConnectDialog, ShowOnce } from "./ConnectDialog";
import { useNames } from "./names";

const GOOGLE = "google";
/** A little longer than a Telegram link works. */
const WAIT_MS = 16 * 60_000;

const hasFields = (c: Connector) => Object.keys(c.connect_schema.properties ?? {}).length > 0;
/** Some services work with the user's own keys where the platform has none. */
const canConnect = (c: Connector) => c.configured || (c.auth_kind === "platform" && hasFields(c));

export function Services({ all, reload }: { all: Connector[]; reload: () => void }) {
  const t = useTranslations("p2");
  const names = useNames();
  const toast = useToast();
  /** What is running, so only its own button spins. */
  const [busy, setBusy] = useState<string | null>(null);
  const [form, setForm] = useState<Connector | null>(null);
  const [made, setMade] = useState<{ id: string; result: Connected } | null>(null);
  const [removing, setRemoving] = useState<{ connector: Connector; account: Account } | null>(null);

  const run = async (key: string, work: () => Promise<unknown>) => {
    setBusy(key);
    try {
      await work();
    } catch (error) {
      toast(error instanceof Error ? error.message : t("failed"), "danger");
    } finally {
      setBusy(null);
    }
  };

  const connect = (connector: Connector, fields: Record<string, unknown>) =>
    run(connector.id, async () => {
      const result = await api.connect(connector.id, fields);
      setForm(null);
      if (Object.keys(result.show_once).length > 0) setMade({ id: connector.id, result });
      else toast(t("nowConnected", { name: connector.name }), "ok");
      reload();
    });

  const start = (connector: Connector) => {
    if (connector.auth_kind === "oauth") {
      return run(
        connector.id,
        connector.group === GOOGLE
          ? () => api.signIn(GOOGLE, [connector.id])
          : () => api.signIn(connector.id),
      );
    }
    if (hasFields(connector)) return setForm(connector);
    return connect(connector, {});
  };

  const test = (connector: Connector, account: Account) =>
    run(`test:${account.id}`, async () => {
      const { ok, message } = await api.test(connector.id, account.id);
      toast(ok ? t("testOk", { name: connector.name }) : message, ok ? "ok" : "danger");
      reload();
    });

  const remove = () => {
    if (!removing) return;
    const { connector, account } = removing;
    return run("remove", async () => {
      await api.disconnect(connector.id, account.id);
      setRemoving(null);
      toast(t("disconnected", { name: connector.name }), "ok");
      reload();
    });
  };

  const accountRows = (connector: Connector) =>
    connector.accounts.map((account) => (
      <AccountRow
        key={account.id}
        connector={connector}
        account={account}
        testing={busy === `test:${account.id}`}
        connecting={busy === connector.id}
        onReconnect={() => start(connector)}
        onTest={() => test(connector, account)}
        onRemove={() => setRemoving({ connector, account })}
      />
    ));

  const google = all.filter((c) => c.group === GOOGLE);
  const others = all.filter((c) => c.group !== GOOGLE);
  const broken = all.flatMap((connector) =>
    connector.accounts.filter((a) => a.needs_reconnect).map((account) => ({ connector, account })),
  );
  const pending = all.some((c) => c.accounts.some((a) => a.status === "pending"));
  const madeFor = made && all.find((c) => c.id === made.id);

  return (
    <div className="space-y-4">
      {pending && <Recheck reload={reload} />}

      {broken.length > 0 && (
        <div
          role="alert"
          className="space-y-1 rounded-xl border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] p-4 text-sm text-[var(--warn)]"
        >
          <p className="font-medium">
            {t("reconnect.title", { names: broken.map((b) => b.connector.name).join(", ") })}
          </p>
          <p className="text-xs leading-relaxed">{t("reconnect.body")}</p>
        </div>
      )}

      {google.length > 0 && (
        <GoogleCard
          services={google}
          busy={busy === GOOGLE}
          rows={accountRows}
          onConnect={(ids) => run(GOOGLE, () => api.signIn(GOOGLE, ids))}
        />
      )}

      <div className="grid gap-4 md:grid-cols-2">
        {others.map((connector) => {
          const full = connector.accounts.length >= connector.max_accounts;
          return (
            <Card key={connector.id}>
              <CardHeader
                title={connector.name}
                subtitle={names.about(connector)}
                action={connector.accounts.length === 0 && <Availability ready={canConnect(connector)} />}
              />
              <div className="space-y-3">
                {accountRows(connector)}
                {!full && canConnect(connector) && (
                  <Button
                    size="sm"
                    variant={connector.accounts.length ? "secondary" : "primary"}
                    loading={busy === connector.id}
                    onClick={() => start(connector)}
                  >
                    {connector.accounts.length ? t("addAnother") : t("connect")}
                  </Button>
                )}
                {!full && !canConnect(connector) && <NotReady />}
              </div>
            </Card>
          );
        })}
      </div>

      {form && (
        <ConnectDialog
          connector={form}
          busy={busy === form.id}
          onClose={() => setForm(null)}
          onSubmit={(fields) => connect(form, fields)}
        />
      )}
      {made && madeFor && (
        <ShowOnce
          connector={madeFor}
          made={made.result}
          account={madeFor.accounts.find((a) => a.id === made.result.account.id)}
          onClose={() => setMade(null)}
        />
      )}
      <Modal
        open={removing !== null}
        onClose={() => setRemoving(null)}
        title={t("remove.title", { name: removing?.connector.name ?? "" })}
        footer={
          <>
            <Button variant="ghost" onClick={() => setRemoving(null)}>
              {t("cancel")}
            </Button>
            <Button variant="danger" onClick={remove} loading={busy === "remove"}>
              {t("disconnect")}
            </Button>
          </>
        }
      >
        <div className="space-y-2 text-sm leading-relaxed text-[var(--text-muted)]">
          <p>{t("remove.body")}</p>
          {removing?.connector.group === GOOGLE && <p>{t("remove.google")}</p>}
        </div>
      </Modal>
    </div>
  );
}

/** Google's services share one sign-in, which asks only for those ticked. */
function GoogleCard({
  services,
  busy,
  rows,
  onConnect,
}: {
  services: Connector[];
  busy: boolean;
  rows: (connector: Connector) => ReactNode;
  onConnect: (ids: string[]) => void;
}) {
  const t = useTranslations("p2");
  const names = useNames();
  const [choice, setChoice] = useState<string[] | null>(null);

  const open = services.filter((c) => c.configured);
  const todo = open.filter((c) => c.accounts.every((a) => a.needs_reconnect));
  const chosen = (choice ?? todo.map((c) => c.id)).filter((id) => open.some((c) => c.id === id));
  const toggle = (id: string) =>
    setChoice(chosen.includes(id) ? chosen.filter((c) => c !== id) : [...chosen, id]);

  return (
    <Card>
      <CardHeader
        title="Google"
        subtitle={t("google.subtitle")}
        action={open.length === 0 && <Availability ready={false} />}
      />
      <ul className="divide-y border-y">
        {services.map((service) => {
          const id = `google-${service.id}`;
          return (
            <li key={service.id} className="space-y-3 py-3">
              <div className="flex items-start gap-3">
                <input
                  id={id}
                  type="checkbox"
                  className="mt-0.5 h-4 w-4 accent-[var(--accent)]"
                  checked={chosen.includes(service.id)}
                  disabled={!service.configured}
                  onChange={() => toggle(service.id)}
                  aria-describedby={`${id}-about`}
                />
                <div className="min-w-0">
                  <label htmlFor={id} className="text-sm font-medium">
                    {service.name}
                  </label>
                  <p id={`${id}-about`} className="mt-0.5 text-xs leading-relaxed text-[var(--text-muted)]">
                    {names.about(service)}
                  </p>
                </div>
              </div>
              {service.accounts.length > 0 && <div className="pl-7">{rows(service)}</div>}
            </li>
          );
        })}
      </ul>
      <div className="mt-4 space-y-2">
        {open.length === 0 ? (
          <NotReady />
        ) : (
          <>
            <Button
              variant="primary"
              loading={busy}
              disabled={chosen.length === 0}
              onClick={() => onConnect(chosen)}
            >
              {t("google.connect", { count: chosen.length })}
            </Button>
            <p className="text-xs leading-relaxed text-[var(--text-dim)]">{t("google.hint")}</p>
          </>
        )}
      </div>
    </Card>
  );
}

const STATUS_TONE: Record<Account["status"], Tone> = {
  connected: "ok",
  pending: "info",
  error: "warn",
};

function AccountRow({
  connector,
  account,
  testing,
  connecting,
  onReconnect,
  onTest,
  onRemove,
}: {
  connector: Connector;
  account: Account;
  testing: boolean;
  connecting: boolean;
  onReconnect: () => void;
  onTest: () => void;
  onRemove: () => void;
}) {
  const t = useTranslations("p2");
  const sheet = account.settings.spreadsheet_url;
  // ISO times of one server compare as text.
  const failed = account.last_error_at !== null && account.last_error_at > (account.last_ok_at ?? "");
  // Another sign-in or another link; a service with several accounts is added again instead.
  const again = account.status !== "connected" && connector.max_accounts === 1;

  return (
    <div className="flex flex-wrap items-center gap-2">
      <Badge tone={STATUS_TONE[account.status]}>{t(`status.${account.status}`)}</Badge>
      {account.label && <span className="min-w-0 break-all text-xs">{account.label}</span>}
      {account.status === "connected" && failed && (
        <span className="text-xs text-[var(--warn)]">{t("lastFailed")}</span>
      )}
      {typeof sheet === "string" && sheet.startsWith("https://") && (
        <a href={sheet} target="_blank" rel="noopener noreferrer" className="text-xs underline">
          {t("openSheet")}
        </a>
      )}
      <div className="ml-auto flex gap-1">
        {again && (
          <Button size="sm" variant="primary" loading={connecting} onClick={onReconnect}>
            {account.status === "pending" ? t("newLink") : t("reconnect.action")}
          </Button>
        )}
        {account.status === "connected" && (
          <Button size="sm" variant="ghost" loading={testing} onClick={onTest}>
            {t("test")}
          </Button>
        )}
        <Button size="sm" variant="ghost" onClick={onRemove}>
          {t("disconnect")}
        </Button>
      </div>
    </div>
  );
}

function Availability({ ready }: { ready: boolean }) {
  const t = useTranslations("p2.status");
  return <Badge>{ready ? t("off") : t("notReady")}</Badge>;
}

function NotReady() {
  const t = useTranslations("p2");
  return <p className="text-xs leading-relaxed text-[var(--text-dim)]">{t("notReady")}</p>;
}

/** Looks again while a step is left to do elsewhere, such as pressing Start in Telegram. */
function Recheck({ reload }: { reload: () => void }) {
  useEffect(() => {
    const timer = setInterval(reload, 4_000);
    const stop = setTimeout(() => clearInterval(timer), WAIT_MS);
    return () => {
      clearInterval(timer);
      clearTimeout(stop);
    };
  }, [reload]);
  return null;
}
