"use client";

/** Voice catalogue browser — fetches live from whichever TTS provider is selected. */

import { Search, Volume2, Waves } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  ButtonLink,
  Card,
  EmptyState,
  ErrorState,
  Input,
  Select,
  Skeleton,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import { useSession } from "@/lib/session";
import type { Voice } from "@/lib/types";

export default function VoicesPage() {
  const t = useTranslations("pages.voices");
  const toast = useToast();
  const { isAdmin } = useSession();

  const catalogue = useAsync(async () => {
    const [providers, defaults] = await Promise.all([api.providers.list("tts"), api.meta.defaults()]);
    const listable = providers.filter((p) => p.supports_voice_listing);
    // The voice new agents get, so one the platform supplies.
    const usual = defaults.tts.links[0]?.provider;
    return { listable, first: (listable.find((p) => p.id === usual) ?? listable[0])?.id ?? "" };
  }, []);
  const languages = useAsync(() => api.meta.languages(), []).data ?? [];
  const [chosen, setProvider] = useState("");
  const providers = catalogue.data?.listable ?? [];
  const provider = chosen || (catalogue.data?.first ?? "");
  const [language, setLanguage] = useState("");
  const [search, setSearch] = useState("");

  const [result, setResult] = useState<{
    key: string;
    voices: Voice[];
    error: string | null;
  } | null>(null);
  const requested = `${provider}:${language}`;
  const loading = catalogue.loading || (Boolean(provider) && result?.key !== requested);
  const voices = result?.voices ?? [];
  const error = result?.error ?? null;

  useEffect(() => {
    if (!provider) return;
    let cancelled = false;
    const settle = (voices: Voice[], error: string | null) => {
      if (!cancelled) setResult({ key: requested, voices, error });
    };
    api.providers
      .voices(provider, language || undefined)
      .then((voices) => settle(voices, null))
      .catch((err) => settle([], err instanceof Error ? err.message : "Could not load voices"));
    return () => {
      cancelled = true;
    };
  }, [provider, language, requested]);

  const filtered = voices.filter((voice) =>
    !search
      ? true
      : `${voice.name} ${voice.description} ${voice.accent ?? ""} ${voice.gender ?? ""}`
          .toLowerCase()
          .includes(search.toLowerCase()),
  );

  const play = (voice: Voice) => {
    if (!voice.preview_url) {
      toast("This provider does not expose a preview clip for that voice.", "neutral");
      return;
    }
    new Audio(voice.preview_url).play().catch(() => toast("Could not play the preview.", "danger"));
  };

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
      />

      <Card className="mb-4" padded={false}>
        <div className="flex flex-wrap items-center gap-2 p-3">
          <div className="w-52">
            <Select
              label="Provider"
              value={provider}
              onChange={setProvider}
              options={providers.map((p) => ({ value: p.id, label: p.name }))}
              placeholder="Choose a provider"
            />
          </div>
          <div className="w-56">
            <Select
              label="Language"
              value={language}
              onChange={setLanguage}
              options={[
                { value: "", label: "All languages" },
                ...languages.map((l) => ({ value: l.code, label: `${l.flag} ${l.name}` })),
              ]}
            />
          </div>
          <div className="relative min-w-52 flex-1">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-dim)]" />
            <Input value={search} onChange={setSearch} placeholder="Search voices" className="pl-9" />
          </div>
          <span className="text-xs text-[var(--text-dim)] tabular-nums">{filtered.length} voices</span>
        </div>
      </Card>

      {loading ? (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
          {Array.from({ length: 8 }).map((_, i) => (
            <Skeleton key={i} className="h-28" />
          ))}
        </div>
      ) : catalogue.error ? (
        <Card>
          <ErrorState message={catalogue.error} onRetry={catalogue.reload} />
        </Card>
      ) : error ? (
        <Card>
          <EmptyState
            icon={<Waves className="h-8 w-8" />}
            title="Could not load voices"
            description={
              isAdmin
                ? `${error} — most providers need a credential before their catalogue is readable.`
                : "This voice service is not available right now. Choose another one above, or try again later."
            }
            action={isAdmin && <ButtonLink href="/credentials">Add a credential</ButtonLink>}
          />
        </Card>
      ) : !filtered.length ? (
        <Card>
          <EmptyState
            icon={<Waves className="h-8 w-8" />}
            title="No voices found"
            description="Try a different provider or clear the language filter."
          />
        </Card>
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
          {filtered.map((voice) => (
            <Card key={`${voice.provider}-${voice.id}`}>
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <h3 className="truncate text-sm font-semibold">{voice.name}</h3>
                  <p className="truncate font-mono text-[10px] text-[var(--text-dim)]">{voice.id}</p>
                </div>
                {voice.preview_url && (
                  <button
                    onClick={() => play(voice)}
                    title="Play preview"
                    aria-label={`Play ${voice.name}`}
                    className="rounded-md p-1.5 text-[var(--text-dim)] transition-colors hover:bg-[var(--surface-3)] hover:text-[var(--accent)]"
                  >
                    <Volume2 className="h-4 w-4" />
                  </button>
                )}
              </div>

              <div className="mt-2 flex flex-wrap gap-1">
                {voice.gender && <Badge>{voice.gender}</Badge>}
                {voice.accent && <Badge tone="accent">{voice.accent}</Badge>}
                {voice.languages.slice(0, 2).map((code) => (
                  <Badge key={code} tone="info">
                    {code}
                  </Badge>
                ))}
              </div>

              {voice.description && (
                <p className="mt-2 line-clamp-2 text-xs text-[var(--text-muted)] leading-relaxed">
                  {voice.description}
                </p>
              )}
            </Card>
          ))}
        </div>
      )}
    </>
  );
}
