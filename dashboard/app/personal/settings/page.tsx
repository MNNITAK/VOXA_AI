"use client";

import { CalendarClock, KeyRound, Mic, Phone as PhoneIcon, Plus, Star, Trash2, UserRound } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";

import { WhoAnswersMe } from "@/components/agents/WhoAnswers";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  CardHeader,
  ErrorState,
  Field,
  Input,
  Select,
  Skeleton,
  Toggle,
  useToast,
  type Tone,
} from "@/components/ui";
import { personal, when, type DailyCall, type DailyCalls, type Phone, type Profile } from "@/features/p1.api";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

const TONE: Record<Phone["status"], Tone> = {
  unverified: "neutral",
  verified: "ok",
  claiming: "warn",
  contested: "danger",
};

/** Runs a request, says how it went, and answers whether it worked. */
function useAttempt() {
  const t = useTranslations("p1");
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const attempt = async (work: () => Promise<unknown>, done: string): Promise<boolean> => {
    setBusy(true);
    try {
      await work();
      toast(done, "ok");
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : t("failed"), "danger");
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { busy, attempt };
}

export default function AssistantSettingsPage() {
  const t = useTranslations("p1");
  const { data: profile, error, reload } = useAsync(() => personal.profile(), []);

  return (
    <>
      <PageHeader
        title={t("settings.title")}
        description={t("settings.description")}
        actions={
          profile?.personal_agent_id && (
            <ButtonLink href={`/try/${profile.personal_agent_id}`} variant="primary">
              <Mic className="h-3.5 w-3.5" /> {t("settings.talk")}
            </ButtonLink>
          )
        }
      />
      {error && !profile ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !profile ? (
        <Skeleton className="h-64" />
      ) : (
        <div className="space-y-4">
          <AboutYou profile={profile} />
          <Phones />
          <WhoAnswersMe assistantId={profile.personal_agent_id} />
          <DailyCallSettings />
          <Pin profile={profile} reload={reload} />
        </div>
      )}
    </>
  );
}

function AboutYou({ profile }: { profile: Profile }) {
  const t = useTranslations("p1");
  const { busy, attempt } = useAttempt();
  const { data: languages } = useAsync(() => api.meta.languages(), []);
  const [name, setName] = useState(profile.display_name ?? "");
  const [language, setLanguage] = useState(profile.language ?? "");
  const [zone, setZone] = useState(profile.timezone ?? "");
  const zones = [...new Set([zone, ...Intl.supportedValuesOf("timeZone")])].filter(Boolean);

  return (
    <Card>
      <CardHeader
        icon={<UserRound className="h-4 w-4" />}
        title={t("settings.you")}
        subtitle={t("settings.youHint")}
      />
      <div className="grid gap-4 sm:grid-cols-3">
        <Field label={t("settings.name")}>
          <Input value={name} onChange={setName} />
        </Field>
        <Field label={t("settings.language")} hint={t("settings.languageHint")}>
          <Select
            value={language}
            onChange={setLanguage}
            placeholder={t("settings.agentLanguage")}
            options={(languages ?? []).map((l) => ({ value: l.code, label: l.name }))}
          />
        </Field>
        <Field label={t("settings.zone")}>
          <Select value={zone} onChange={setZone} options={zones.map((z) => ({ value: z, label: z }))} />
        </Field>
      </div>
      <div className="mt-4 flex justify-end">
        <Button
          variant="primary"
          loading={busy}
          onClick={() =>
            void attempt(
              () =>
                personal.saveProfile({
                  display_name: name.trim() || null,
                  language: language || null,
                  timezone: zone || null,
                }),
              t("saved"),
            )
          }
        >
          {t("save")}
        </Button>
      </div>
    </Card>
  );
}

function Phones() {
  const t = useTranslations("p1");
  const locale = useLocale();
  const { busy, attempt } = useAttempt();
  const { data: phones, error, reload } = useAsync(() => personal.phones.list(), []);
  const [number, setNumber] = useState("");
  const [label, setLabel] = useState("");
  /** The phone whose code was just spoken. */
  const [asking, setAsking] = useState<string | null>(null);
  const [code, setCode] = useState("");

  const run = async (work: () => Promise<unknown>, done: string) => {
    const worked = await attempt(work, done);
    if (worked) reload();
    return worked;
  };

  return (
    <Card>
      <CardHeader
        icon={<PhoneIcon className="h-4 w-4" />}
        title={t("phones.title")}
        subtitle={t("phones.hint")}
      />
      {error && !phones ? (
        <ErrorState message={error} onRetry={reload} />
      ) : !phones ? (
        <Skeleton className="h-16" />
      ) : (
        <ul className="divide-y divide-[var(--border)]">
          {phones.map((phone) => (
            <li key={phone.id} className="space-y-2 py-3 first:pt-0">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-sm font-semibold">{phone.e164}</span>
                {phone.label && <span className="text-xs text-[var(--text-muted)]">{phone.label}</span>}
                <Badge tone={TONE[phone.status]}>{t(`phones.status.${phone.status}`)}</Badge>
                {phone.is_primary && <Badge tone="accent">{t("phones.primary")}</Badge>}
                <span className="ml-auto flex gap-1">
                  {phone.status === "unverified" && (
                    <Button
                      size="sm"
                      disabled={busy}
                      onClick={async () => {
                        if (await attempt(() => personal.phones.verify(phone.id), t("phones.calling"))) {
                          setCode("");
                          setAsking(phone.id);
                        }
                      }}
                    >
                      {t("phones.verify")}
                    </Button>
                  )}
                  {phone.status === "verified" && !phone.is_primary && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={busy}
                      title={t("phones.makePrimary")}
                      onClick={() => void run(() => personal.phones.makePrimary(phone.id), t("saved"))}
                    >
                      <Star className="h-3 w-3" />
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    title={t("delete")}
                    onClick={() =>
                      confirm(t("phones.confirmDelete", { number: phone.e164 })) &&
                      void run(() => personal.phones.remove(phone.id), t("phones.removed"))
                    }
                  >
                    <Trash2 className="h-3 w-3" />
                  </Button>
                </span>
              </div>
              {phone.claim_until && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--text-muted)]">
                  <span>{t(`phones.until.${phone.status}`, { when: when(phone.claim_until, locale) })}</span>
                  {phone.status === "contested" && (
                    <>
                      <Button
                        size="sm"
                        variant="danger"
                        disabled={busy}
                        onClick={() => void run(() => personal.phones.blockClaim(phone.id), t("phones.blocked"))}
                      >
                        {t("phones.block")}
                      </Button>
                      <Button
                        size="sm"
                        disabled={busy}
                        onClick={() =>
                          confirm(t("phones.confirmRelease", { number: phone.e164 })) &&
                          void run(() => personal.phones.release(phone.id), t("phones.released"))
                        }
                      >
                        {t("phones.release")}
                      </Button>
                    </>
                  )}
                </div>
              )}
              {asking === phone.id && phone.status === "unverified" && (
                <form
                  className="flex flex-wrap items-end gap-2"
                  onSubmit={async (event) => {
                    event.preventDefault();
                    if (await run(() => personal.phones.confirm(phone.id, code), t("phones.confirmed"))) {
                      setAsking(null);
                    }
                  }}
                >
                  <Field label={t("phones.code")} hint={t("phones.codeHint")}>
                    <Input value={code} onChange={(v) => setCode(v.replace(/\D/g, "").slice(0, 6))} />
                  </Field>
                  <Button type="submit" variant="primary" loading={busy} disabled={code.length !== 6}>
                    {t("phones.confirm")}
                  </Button>
                </form>
              )}
            </li>
          ))}
        </ul>
      )}
      <p className="mt-3 text-xs text-[var(--text-dim)]">{t("phones.unasked")}</p>
      <form
        className="mt-3 flex flex-wrap items-end gap-3 border-t pt-4"
        onSubmit={async (event) => {
          event.preventDefault();
          if (await run(() => personal.phones.add(number.trim(), label.trim()), t("phones.added"))) {
            setNumber("");
            setLabel("");
          }
        }}
      >
        <Field label={t("phones.number")}>
          <Input value={number} onChange={setNumber} placeholder="+91 98765 43210" />
        </Field>
        <Field label={t("phones.label")}>
          <Input value={label} onChange={setLabel} placeholder={t("phones.labelExample")} />
        </Field>
        <Button type="submit" loading={busy} disabled={!number.trim()}>
          <Plus className="h-3.5 w-3.5" /> {t("phones.add")}
        </Button>
      </form>
    </Card>
  );
}

function DailyCallSettings() {
  const t = useTranslations("p1");
  const { busy, attempt } = useAttempt();
  const { data: calls, error, reload } = useAsync(() => personal.dailyCalls(), []);

  const save = async (name: keyof DailyCalls, change: Partial<DailyCall>) => {
    if (!calls || busy) return; // each save sends both calls
    const body = { ...calls, [name]: { ...calls[name], ...change } };
    if (await attempt(() => personal.saveDailyCalls(body), t("saved"))) reload();
  };

  return (
    <Card>
      <CardHeader
        icon={<CalendarClock className="h-4 w-4" />}
        title={t("daily.title")}
        subtitle={t("daily.hint")}
      />
      {error && !calls ? (
        <ErrorState message={error} onRetry={reload} />
      ) : !calls ? (
        <Skeleton className="h-24" />
      ) : (
        <div className="space-y-4">
          {(["morning", "evening"] as const).map((name) => (
            <div key={name} className="space-y-3">
              <Toggle
                checked={calls[name].enabled}
                onChange={(enabled) => void save(name, { enabled })}
                label={t(`daily.${name}`)}
                hint={t(`daily.${name}Hint`)}
              />
              {calls[name].enabled && (
                <div className="flex flex-wrap items-end gap-4 pl-4">
                  <TimeOfDay
                    key={calls[name].at}
                    saved={calls[name].at.slice(0, 5)}
                    busy={busy}
                    onSave={(at) => void save(name, { at })}
                  />
                  <Toggle
                    checked={calls[name].skip_empty}
                    onChange={(skip_empty) => void save(name, { skip_empty })}
                    label={t("daily.skipEmpty")}
                  />
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

function TimeOfDay({ saved, busy, onSave }: { saved: string; busy: boolean; onSave: (at: string) => void }) {
  const t = useTranslations("p1");
  const [at, setAt] = useState(saved);

  return (
    <div className="flex items-end gap-2">
      <Field label={t("daily.at")}>
        <Input type="time" value={at} onChange={setAt} />
      </Field>
      <Button disabled={busy || !at || at === saved} onClick={() => onSave(at)}>
        {t("save")}
      </Button>
    </div>
  );
}

function Pin({ profile, reload }: { profile: Profile; reload: () => void }) {
  const t = useTranslations("p1");
  const { busy, attempt } = useAttempt();
  const [current, setCurrent] = useState("");
  const [pin, setPin] = useState("");
  const digits = (value: string) => value.replace(/\D/g, "").slice(0, 8);

  const run = async (work: () => Promise<unknown>, done: string) => {
    if (await attempt(work, done)) {
      setCurrent("");
      setPin("");
      reload();
    }
  };

  return (
    <Card>
      <CardHeader
        icon={<KeyRound className="h-4 w-4" />}
        title={
          <span className="flex items-center gap-2">
            {t("pin.title")}
            <Badge tone={profile.has_pin ? "ok" : "warn"}>{t(profile.has_pin ? "pin.set" : "pin.notSet")}</Badge>
          </span>
        }
        subtitle={t("pin.hint")}
      />
      <form
        className="flex flex-wrap items-end gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          void run(() => personal.setPin(pin, current), t("pin.saved"));
        }}
      >
        {profile.has_pin && (
          <Field label={t("pin.current")}>
            <Input type="password" value={current} onChange={(v) => setCurrent(digits(v))} />
          </Field>
        )}
        <Field label={t("pin.new")}>
          <Input type="password" value={pin} onChange={(v) => setPin(digits(v))} />
        </Field>
        <Button
          type="submit"
          variant="primary"
          loading={busy}
          disabled={pin.length < 6 || (profile.has_pin && current.length < 6)}
        >
          {t(profile.has_pin ? "pin.change" : "pin.save")}
        </Button>
        {profile.has_pin && (
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() =>
              confirm(t("pin.confirmReset")) && void run(() => personal.resetPin(), t("pin.wasReset"))
            }
          >
            {t("pin.reset")}
          </Button>
        )}
      </form>
      <div className="mt-4 border-t pt-3">
        <Toggle
          checked={profile.require_pin_inbound}
          onChange={(on) => void run(() => personal.saveProfile({ require_pin_inbound: on }), t("saved"))}
          label={t("pin.require")}
          hint={t("pin.requireHint")}
        />
      </div>
    </Card>
  );
}
