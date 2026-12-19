"use client";

/**
 * Agent configuration editor.
 *
 * Every field here maps 1:1 onto `core.config.schemas.AgentConfig`; the form is
 * seeded from `/meta/defaults` so a new backend field shows up without a
 * frontend change. Grouped into tabs because the full config is ~40 fields and
 * a single scroll would be unusable.
 *
 * The prompt preview is the important affordance: operators tune persona, role
 * and style as separate inputs, and this shows them the exact text the model
 * receives — including any `{{variable}}` that will be spoken literally because
 * nothing filled it in.
 */

import {
  Bot,
  Eye,
  Languages,
  Save,
  Settings2,
  Sparkles,
  Timer,
  Waves,
  Wrench,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { CallerTools } from "@/components/agents/CallerTools";
import { ChainEditor } from "@/components/agents/ChainEditor";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  Field,
  Input,
  Modal,
  SectionTitle,
  Select,
  Slider,
  Tabs,
  Textarea,
  Toggle,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { isRtl } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { AgentConfig, EnumOption, Language, ProviderInfo, Voice } from "@/lib/types";

const TABS = [
  { id: "persona", label: "Persona", icon: Bot },
  { id: "language", label: "Language", icon: Languages },
  { id: "voice", label: "Voice", icon: Waves },
  { id: "providers", label: "Providers", icon: Settings2 },
  { id: "behaviour", label: "Turn-taking", icon: Timer },
  { id: "tools", label: "Tools", icon: Wrench },
];

export function AgentEditor({
  initialName,
  initialDescription,
  initialConfig,
  onSave,
  saving,
  headerExtra,
}: {
  initialName: string;
  initialDescription: string;
  initialConfig: AgentConfig;
  onSave: (name: string, description: string, config: AgentConfig) => void;
  saving?: boolean;
  headerExtra?: React.ReactNode;
}) {
  const toast = useToast();

  const [tab, setTab] = useState("persona");
  const [name, setName] = useState(initialName);
  const [description, setDescription] = useState(initialDescription);
  const [config, setConfig] = useState<AgentConfig>(initialConfig);

  const [enums, setEnums] = useState<Record<string, EnumOption[]>>({});
  const [languages, setLanguages] = useState<Language[]>([]);
  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [voiceList, setVoiceList] = useState<{ key: string; voices: Voice[] } | null>(null);

  const [preview, setPreview] = useState<{
    prompt: string;
    estimated_tokens: number;
    unresolved_variables: string[];
  } | null>(null);
  const [showPreview, setShowPreview] = useState(false);

  useEffect(() => {
    api.meta.enums().then(setEnums).catch(() => {});
    api.meta.languages().then(setLanguages).catch(() => {});
    api.providers.list().then(setProviders).catch(() => {});
  }, []);

  const outputLanguage = config.language.output_language;
  const rtl = isRtl(outputLanguage);
  const languageSpec = languages.find((l) => l.code === outputLanguage);

  const set = <K extends keyof AgentConfig>(key: K, value: AgentConfig[K]) =>
    setConfig((c) => ({ ...c, [key]: value }));

  const setNested = <S extends keyof AgentConfig>(section: S, patch: Record<string, unknown>) =>
    setConfig((c) => ({ ...c, [section]: { ...(c[section] as object), ...patch } }));

  // Reload the voice catalogue whenever the TTS primary or language changes -
  // voice ids are provider-specific, so a stale list would offer invalid ones.
  const ttsPrimary = config.tts.links[0]?.provider;
  const voicesKey = `${ttsPrimary}:${outputLanguage}`;
  const loadingVoices = Boolean(ttsPrimary) && voiceList?.key !== voicesKey;
  const voices = voiceList?.key === voicesKey ? voiceList.voices : [];
  useEffect(() => {
    if (!ttsPrimary) return;
    let cancelled = false;
    const settle = (voices: Voice[]) => {
      if (!cancelled) setVoiceList({ key: voicesKey, voices });
    };
    api.providers
      .voices(ttsPrimary, outputLanguage)
      .then(settle)
      .catch(() => settle([]));
    return () => {
      cancelled = true;
    };
  }, [ttsPrimary, outputLanguage, voicesKey]);

  const openPreview = async () => {
    try {
      const result = await api.agents.previewPrompt({ ...config, name });
      setPreview(result);
      setShowPreview(true);
    } catch (err) {
      toast(err instanceof Error ? err.message : "Preview failed", "danger");
    }
  };

  const languageOptions = useMemo(
    () => languages.map((l) => ({ value: l.code, label: `${l.flag} ${l.name} — ${l.native_name}` })),
    [languages],
  );

  const submit = () => {
    if (!name.trim()) {
      toast("Give the agent a name.", "warn");
      setTab("persona");
      return;
    }
    onSave(name.trim(), description, { ...config, name: name.trim() });
  };

  return (
    <div className="space-y-5">
      <Card>
        <div className="grid gap-4 md:grid-cols-[2fr_1fr]">
          <Field label="Agent name" required hint="Also the name the agent uses on the call.">
            <Input value={name} onChange={setName} placeholder="e.g. Mandarin Sales Qualifier" />
          </Field>
          <Field label="Internal description" hint="Not spoken. For your team.">
            <Input value={description} onChange={setDescription} placeholder="What this agent does" />
          </Field>
        </div>
        <div className="mt-4 flex flex-wrap items-center gap-2 border-t pt-4">
          <Button variant="primary" onClick={submit} loading={saving}>
            <Save className="h-3.5 w-3.5" /> Save agent
          </Button>
          <Button onClick={openPreview}>
            <Eye className="h-3.5 w-3.5" /> Preview prompt
          </Button>
          {headerExtra}
          {languageSpec && (
            <Badge tone="accent" className="ml-auto">
              {languageSpec.flag} {languageSpec.native_name}
            </Badge>
          )}
        </div>
      </Card>

      <Tabs tabs={TABS.map((t) => ({ id: t.id, label: t.label }))} active={tab} onChange={setTab} />

      {/* ---------------------------------------------------------------- */}
      {tab === "persona" && (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader title="Role & personality" subtitle="Shapes how the agent presents itself" />
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="Role">
                <Select
                  value={config.role}
                  onChange={(v) => set("role", v)}
                  options={enums.roles ?? []}
                />
              </Field>
              <Field label="Personality">
                <Select
                  value={config.personality}
                  onChange={(v) => set("personality", v)}
                  options={enums.personalities ?? []}
                />
              </Field>
              <Field label="Speaking style">
                <Select
                  value={config.speaking_style}
                  onChange={(v) => set("speaking_style", v)}
                  options={enums.speaking_styles ?? []}
                />
              </Field>
              <Field label="Response length" hint="Caps how much the agent says per turn">
                <Select
                  value={config.response_length}
                  onChange={(v) => set("response_length", v)}
                  options={enums.response_lengths ?? []}
                />
              </Field>
            </div>
          </Card>

          <Card>
            <CardHeader title="Generation" subtitle="Model sampling and length limits" />
            <div className="space-y-5">
              <Field
                label="Temperature"
                hint="Lower is more consistent and on-script; higher is more varied."
              >
                <Slider
                  value={config.temperature}
                  onChange={(v) => set("temperature", v)}
                  min={0}
                  max={2}
                  step={0.05}
                  leftLabel="Predictable"
                  rightLabel="Creative"
                />
              </Field>
              <Field
                label="Max tokens per reply"
                hint="Hard ceiling. Response length above also caps this."
              >
                <Input
                  type="number"
                  value={String(config.max_tokens)}
                  onChange={(v) => set("max_tokens", Number(v) || 250)}
                />
              </Field>
              <Field label="Max call duration (seconds)" hint="The call ends automatically after this.">
                <Input
                  type="number"
                  value={String(config.max_call_duration_s)}
                  onChange={(v) => set("max_call_duration_s", Number(v) || 600)}
                />
              </Field>
            </div>
          </Card>

          <Card className="lg:col-span-2">
            <CardHeader
              title="Prompt"
              subtitle="Use {{variable}} placeholders — the call launcher and CSV columns fill them in."
            />
            <div className="space-y-4">
              <Field label="Objective" hint="What this call is trying to achieve.">
                <Textarea
                  value={config.goal}
                  onChange={(v) => set("goal", v)}
                  rows={2}
                  placeholder="Book a 20-minute demo with {{contact_name}} at {{company}}."
                />
              </Field>
              <Field label="Context" hint="Background the agent should know: products, pricing, policies.">
                <Textarea
                  value={config.system_prompt}
                  onChange={(v) => set("system_prompt", v)}
                  rows={6}
                  placeholder="You work for Acme, which sells…"
                />
              </Field>
              <Field
                label="Conversation instructions"
                hint="Rules for how to run the call: what to ask first, what never to say."
              >
                <Textarea
                  value={config.conversation_instructions}
                  onChange={(v) => set("conversation_instructions", v)}
                  rows={4}
                  placeholder="Ask about call volume before mentioning pricing. Never quote a price."
                />
              </Field>
            </div>
          </Card>

          <Card className="lg:col-span-2">
            <CardHeader title="Greeting & closing" />
            <div className="space-y-4">
              <Toggle
                checked={config.wait_for_greeting}
                onChange={(v) => set("wait_for_greeting", v)}
                label="Wait for the caller to speak first"
                hint="Off means the agent speaks as soon as the call connects. On suits inbound calls."
              />
              <Field label="First message" hint="Spoken verbatim on answer. Leave empty to let the model improvise.">
                <Input
                  value={config.first_message}
                  onChange={(v) => set("first_message", v)}
                  dir={rtl ? "rtl" : "ltr"}
                  placeholder="Hello, this is Ava from Acme…"
                />
              </Field>
              <Field label="Closing message" hint="Spoken before hanging up.">
                <Input
                  value={config.end_call_message}
                  onChange={(v) => set("end_call_message", v)}
                  dir={rtl ? "rtl" : "ltr"}
                  placeholder="Thanks for your time, goodbye."
                />
              </Field>
              <VariableEditor
                variables={config.variables}
                onChange={(variables) => set("variables", variables)}
              />
            </div>
          </Card>
        </div>
      )}

      {/* ---------------------------------------------------------------- */}
      {tab === "language" && (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader
              title="Languages"
              subtitle="Input is what the caller speaks; output is what the agent speaks back."
            />
            <div className="space-y-4">
              <Field label="Input language">
                <Select
                  value={config.language.input_language}
                  onChange={(v) => setNested("language", { input_language: v })}
                  options={languageOptions}
                />
              </Field>
              <Field label="Output language">
                <Select
                  value={config.language.output_language}
                  onChange={(v) => setNested("language", { output_language: v })}
                  options={languageOptions}
                />
              </Field>
              <Field
                label="Translation mode"
                hint="Mirror follows whatever language the caller uses. Fixed always replies in the output language."
              >
                <Select
                  value={config.language.translation_mode}
                  onChange={(v) => setNested("language", { translation_mode: v })}
                  options={enums.translation_modes ?? []}
                />
              </Field>
              <Field label="Accent hint" hint="Optional. Provider-dependent, e.g. 'british', 'gulf'.">
                <Input
                  value={config.language.accent ?? ""}
                  onChange={(v) => setNested("language", { accent: v || null })}
                  placeholder="neutral"
                />
              </Field>
            </div>
          </Card>

          <Card>
            <CardHeader
              title="Automatic detection"
              subtitle="Lets the agent switch language mid-call when the caller does."
            />
            <div className="space-y-4">
              <Toggle
                checked={config.language.auto_detect}
                onChange={(v) => setNested("language", { auto_detect: v })}
                label="Detect the spoken language"
                hint="Recognition accuracy improves noticeably when you narrow the candidates below."
              />
              <Toggle
                checked={config.language.switch_providers_on_detect}
                onChange={(v) => setNested("language", { switch_providers_on_detect: v })}
                label="Re-select the voice on switch"
                hint="Picks a voice appropriate to the detected language."
              />

              <div>
                <SectionTitle hint="Restrict detection to the languages you actually expect.">
                  Candidate languages
                </SectionTitle>
                <div className="flex max-h-56 flex-wrap gap-1.5 overflow-y-auto rounded-lg border bg-[var(--surface-2)] p-2">
                  {languages.map((lang) => {
                    const selected = config.language.detect_candidates.includes(lang.code);
                    return (
                      <button
                        key={lang.code}
                        onClick={() =>
                          setNested("language", {
                            detect_candidates: selected
                              ? config.language.detect_candidates.filter((c) => c !== lang.code)
                              : [...config.language.detect_candidates, lang.code],
                          })
                        }
                        className={
                          selected
                            ? "rounded-md border border-[rgba(99,102,241,0.4)] bg-[var(--accent-soft)] px-2 py-1 text-xs text-[#a5a8ff]"
                            : "rounded-md border bg-[var(--surface-3)] px-2 py-1 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
                        }
                      >
                        {lang.flag} {lang.code}
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>
          </Card>
        </div>
      )}

      {/* ---------------------------------------------------------------- */}
      {tab === "voice" && (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader
              title="Voice selection"
              subtitle={`From ${ttsPrimary ?? "the primary TTS provider"}`}
              action={loadingVoices ? <Badge>loading…</Badge> : undefined}
            />
            <div className="space-y-4">
              <Field label="Voice" hint={voices.length ? undefined : "This provider has no catalogue API — enter a voice id below."}>
                {voices.length ? (
                  <Select
                    value={config.voice.voice_id ?? ""}
                    onChange={(v) =>
                      setNested("voice", {
                        voice_id: v || null,
                        voice_name: voices.find((x) => x.id === v)?.name ?? null,
                      })
                    }
                    options={[
                      { value: "", label: "Provider default" },
                      ...voices.map((v) => ({
                        value: v.id,
                        label: `${v.name}${v.gender ? ` · ${v.gender}` : ""}${v.accent ? ` · ${v.accent}` : ""}`,
                      })),
                    ]}
                  />
                ) : (
                  <Input
                    value={config.voice.voice_id ?? ""}
                    onChange={(v) => setNested("voice", { voice_id: v || null })}
                    placeholder="Voice id"
                  />
                )}
              </Field>
              <Field label="Output sample rate">
                <Select
                  value={String(config.voice.sample_rate)}
                  onChange={(v) => setNested("voice", { sample_rate: Number(v) })}
                  options={[
                    { value: "8000", label: "8 kHz — telephony" },
                    { value: "16000", label: "16 kHz" },
                    { value: "22050", label: "22.05 kHz" },
                    { value: "24000", label: "24 kHz — recommended" },
                  ]}
                />
              </Field>
              <Toggle
                checked={config.voice.streaming}
                onChange={(v) => setNested("voice", { streaming: v })}
                label="Stream audio while it generates"
                hint="Keep this on. Turning it off adds the full synthesis time before the agent starts speaking."
              />
            </div>
          </Card>

          <Card>
            <CardHeader
              title="Delivery"
              subtitle="Normalised controls — each provider maps them onto its own API."
            />
            <div className="space-y-5">
              <Field label="Speaking speed">
                <Slider
                  value={config.voice.speed}
                  onChange={(v) => setNested("voice", { speed: v })}
                  min={0.5}
                  max={2}
                  step={0.05}
                  format={(v) => `${v.toFixed(2)}×`}
                  leftLabel="Slower"
                  rightLabel="Faster"
                />
              </Field>
              <Field label="Stability" hint="Higher is more consistent; lower is more expressive but can wander.">
                <Slider
                  value={config.voice.stability}
                  onChange={(v) => setNested("voice", { stability: v })}
                  min={0}
                  max={1}
                  leftLabel="Variable"
                  rightLabel="Stable"
                />
              </Field>
              <Field label="Similarity" hint="How closely to match the reference voice.">
                <Slider
                  value={config.voice.similarity}
                  onChange={(v) => setNested("voice", { similarity: v })}
                  min={0}
                  max={1}
                />
              </Field>
              <Field label="Expressiveness" hint="Above ~0.6 most providers add noticeable latency.">
                <Slider
                  value={config.voice.expressiveness}
                  onChange={(v) => setNested("voice", { expressiveness: v })}
                  min={0}
                  max={1}
                  leftLabel="Flat"
                  rightLabel="Animated"
                />
              </Field>
              <Field label="Voice temperature">
                <Slider
                  value={config.voice.temperature}
                  onChange={(v) => setNested("voice", { temperature: v })}
                  min={0}
                  max={2}
                  step={0.05}
                />
              </Field>
            </div>
          </Card>
        </div>
      )}

      {/* ---------------------------------------------------------------- */}
      {tab === "providers" && (
        <div className="space-y-4">
          {(["stt", "tts", "llm"] as const).map((modality) => (
            <Card key={modality}>
              <CardHeader
                title={
                  modality === "stt"
                    ? "Speech-to-text chain"
                    : modality === "tts"
                      ? "Text-to-speech chain"
                      : "Language model chain"
                }
                subtitle={
                  modality === "stt"
                    ? "Transcribes the caller. Realtime providers give the lowest turn latency."
                    : modality === "tts"
                      ? "Synthesises the agent's voice."
                      : "Generates what the agent says."
                }
              />
              <ChainEditor
                modality={modality}
                chain={config[modality]}
                providers={providers}
                language={outputLanguage}
                recommended={
                  modality === "stt"
                    ? languageSpec?.preferred_stt
                    : modality === "tts"
                      ? languageSpec?.preferred_tts
                      : undefined
                }
                onChange={(chain) => set(modality, chain)}
              />
            </Card>
          ))}
        </div>
      )}

      {/* ---------------------------------------------------------------- */}
      {tab === "behaviour" && (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader
              title="Interruption (barge-in)"
              subtitle="Whether the caller can talk over the agent, and how easily."
            />
            <div className="space-y-5">
              <Toggle
                checked={config.barge_in.enabled}
                onChange={(v) => setNested("barge_in", { enabled: v })}
                label="Allow interruptions"
                hint="The agent stops the moment the caller starts speaking."
              />
              <Field
                label="Interrupt sensitivity"
                hint="High yields easily — good for conversational agents. Low holds the floor through background noise."
              >
                <Slider
                  value={config.barge_in.sensitivity}
                  onChange={(v) => setNested("barge_in", { sensitivity: v })}
                  min={0}
                  max={1}
                  leftLabel="Hold the floor"
                  rightLabel="Yield easily"
                />
              </Field>
              <Field
                label="Minimum speech (ms)"
                hint="Sustained speech required before it counts as an interruption. Filters coughs and line noise."
              >
                <Input
                  type="number"
                  value={String(config.barge_in.min_speech_ms)}
                  onChange={(v) => setNested("barge_in", { min_speech_ms: Number(v) || 240 })}
                />
              </Field>
              <Field
                label="Minimum words"
                hint='Ignores short acknowledgements like "mm-hm" and "right" that mean the caller is still listening.'
              >
                <Input
                  type="number"
                  value={String(config.barge_in.min_words)}
                  onChange={(v) => setNested("barge_in", { min_words: Number(v) || 0 })}
                />
              </Field>
            </div>
          </Card>

          <Card>
            <CardHeader
              title="Turn detection"
              subtitle="Deciding when the caller has finished speaking."
            />
            <div className="space-y-4">
              <Field
                label="End-of-turn silence (ms)"
                hint="After a sentence that sounds finished."
              >
                <Input
                  type="number"
                  value={String(config.turn_detection.silence_ms)}
                  onChange={(v) => setNested("turn_detection", { silence_ms: Number(v) || 700 })}
                />
              </Field>
              <Field
                label="Trailing-off silence (ms)"
                hint="Longer window when the caller stops mid-sentence, so they are not cut off."
              >
                <Input
                  type="number"
                  value={String(config.turn_detection.incomplete_sentence_silence_ms)}
                  onChange={(v) =>
                    setNested("turn_detection", {
                      incomplete_sentence_silence_ms: Number(v) || 1100,
                    })
                  }
                />
              </Field>
              <Field label="Silence timeout (ms)" hint="Nothing at all from the caller → the agent re-engages.">
                <Input
                  type="number"
                  value={String(config.turn_detection.silence_timeout_ms)}
                  onChange={(v) =>
                    setNested("turn_detection", { silence_timeout_ms: Number(v) || 10000 })
                  }
                />
              </Field>
              <Field label="Re-engage attempts" hint="How many times to nudge before hanging up.">
                <Input
                  type="number"
                  value={String(config.turn_detection.max_silence_prompts)}
                  onChange={(v) =>
                    setNested("turn_detection", { max_silence_prompts: Number(v) || 0 })
                  }
                />
              </Field>
              <Field label="Re-engage phrases" hint="One per line, used in order.">
                <Textarea
                  rows={3}
                  value={config.turn_detection.silence_prompts.join("\n")}
                  onChange={(v) =>
                    setNested("turn_detection", {
                      silence_prompts: v.split("\n").filter(Boolean),
                    })
                  }
                />
              </Field>
            </div>
          </Card>
        </div>
      )}

      {/* ---------------------------------------------------------------- */}
      {tab === "tools" && (
        <CallerTools
          allowed={config.third_party_tools ?? []}
          actions={config.caller_actions}
          onAllowed={(tools) => set("third_party_tools", tools)}
          onActions={(actions) => set("caller_actions", actions)}
        />
      )}
      {tab === "tools" && (
        <ToolsTab
          config={config}
          onChange={(tools) => set("tools", tools)}
          transferNumber={config.transfer_number}
          onTransferNumber={(v) => set("transfer_number", v)}
        />
      )}

      <Modal
        open={showPreview}
        onClose={() => setShowPreview(false)}
        title="Compiled system prompt"
        width="max-w-3xl"
        footer={<Button onClick={() => setShowPreview(false)}>Close</Button>}
      >
        {preview && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <Badge tone="accent">~{preview.estimated_tokens} tokens</Badge>
              {preview.unresolved_variables.length > 0 && (
                <Badge tone="warn">
                  Unfilled: {preview.unresolved_variables.join(", ")}
                </Badge>
              )}
            </div>
            {preview.unresolved_variables.length > 0 && (
              <p className="rounded-lg border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] px-3 py-2 text-xs text-[var(--warn)]">
                These placeholders have no value and would be read out literally on a live call. Set
                them under Variables, or supply them per call from the launcher or a CSV column.
              </p>
            )}
            <pre className="max-h-[52vh] overflow-auto whitespace-pre-wrap rounded-lg border bg-[var(--surface-2)] p-3 text-xs leading-relaxed font-mono">
              {preview.prompt}
            </pre>
          </div>
        )}
      </Modal>
    </div>
  );
}

/* ------------------------------------------------------------------ */

function VariableEditor({
  variables,
  onChange,
}: {
  variables: Record<string, string>;
  onChange: (variables: Record<string, string>) => void;
}) {
  const [key, setKey] = useState("");
  const [value, setValue] = useState("");

  const add = () => {
    if (!key.trim()) return;
    onChange({ ...variables, [key.trim()]: value });
    setKey("");
    setValue("");
  };

  return (
    <div>
      <SectionTitle hint="Default values for {{placeholders}}. The call launcher and CSV columns override these.">
        Variables
      </SectionTitle>
      <div className="space-y-1.5">
        {Object.entries(variables).map(([k, v]) => (
          <div key={k} className="flex items-center gap-2 rounded-lg border bg-[var(--surface-2)] px-2.5 py-1.5">
            <code className="text-xs text-[#a5a8ff]">{`{{${k}}}`}</code>
            <span className="truncate text-xs text-[var(--text-muted)]">{v || "(empty)"}</span>
            <button
              onClick={() => {
                const next = { ...variables };
                delete next[k];
                onChange(next);
              }}
              className="ml-auto text-xs text-[var(--text-dim)] hover:text-[var(--danger)]"
            >
              remove
            </button>
          </div>
        ))}
      </div>
      <div className="mt-2 flex gap-2">
        <Input value={key} onChange={setKey} placeholder="variable_name" onKeyDown={(e) => e.key === "Enter" && add()} />
        <Input value={value} onChange={setValue} placeholder="default value" onKeyDown={(e) => e.key === "Enter" && add()} />
        <Button onClick={add}>Add</Button>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */

function ToolsTab({
  config,
  onChange,
  transferNumber,
  onTransferNumber,
}: {
  config: AgentConfig;
  onChange: (tools: AgentConfig["tools"]) => void;
  transferNumber: string | null;
  onTransferNumber: (value: string | null) => void;
}) {
  const { isAdmin } = useSession();
  const hasWebhook = config.tools.some((tool) => tool.kind === "webhook");
  const [builtins, setBuiltins] = useState<Array<Record<string, unknown>>>([]);

  useEffect(() => {
    api.meta.tools().then(setBuiltins).catch(() => {});
  }, []);

  const enabled = new Set(config.tools.map((t) => t.name));

  const toggleBuiltin = (tool: Record<string, unknown>) => {
    const name = tool.name as string;
    if (enabled.has(name)) {
      onChange(config.tools.filter((t) => t.name !== name));
    } else {
      onChange([
        ...config.tools,
        {
          name,
          description: tool.description as string,
          parameters: (tool.parameters as AgentConfig["tools"][number]["parameters"]) ?? [],
          kind: "builtin",
          url: null,
          headers: {},
          timeout_ms: 6000,
          filler_phrase: (tool.filler_phrase as string) ?? null,
          enabled: true,
        },
      ]);
    }
  };

  const addWebhook = () => {
    onChange([
      ...config.tools,
      {
        name: `custom_tool_${config.tools.length + 1}`,
        description: "Describe when the agent should call this.",
        parameters: [],
        kind: "webhook",
        url: "https://",
        headers: {},
        timeout_ms: 6000,
        filler_phrase: "One moment while I check that.",
        enabled: true,
      },
    ]);
  };

  const updateTool = (index: number, patch: Partial<AgentConfig["tools"][number]>) =>
    onChange(config.tools.map((t, i) => (i === index ? { ...t, ...patch } : t)));

  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Card>
        <CardHeader
          title="Built-in tools"
          subtitle="Call-control actions the platform implements for you."
        />
        <div className="space-y-2">
          {builtins.map((tool) => (
            <button
              key={tool.name as string}
              onClick={() => toggleBuiltin(tool)}
              className={
                enabled.has(tool.name as string)
                  ? "w-full rounded-lg border border-[rgba(99,102,241,0.4)] bg-[var(--accent-soft)] p-3 text-left"
                  : "w-full rounded-lg border bg-[var(--surface-2)] p-3 text-left hover:bg-[var(--surface-3)]"
              }
            >
              <div className="flex items-center gap-2">
                <code className="text-xs font-medium">{tool.name as string}</code>
                {enabled.has(tool.name as string) && <Badge tone="accent">enabled</Badge>}
              </div>
              <p className="mt-1 text-xs text-[var(--text-muted)] leading-relaxed">
                {tool.description as string}
              </p>
            </button>
          ))}
        </div>

        <div className="mt-4 border-t pt-4">
          <Field
            label="Default transfer number"
            hint="Used by transfer_call when the model does not specify one."
          >
            <Input
              value={transferNumber ?? ""}
              onChange={(v) => onTransferNumber(v || null)}
              placeholder="+918012345678"
            />
          </Field>
        </div>
      </Card>

      {/* Webhooks are for admins. Others see the card only to remove a saved one,
          without which the API refuses to save the agent. */}
      {(isAdmin || hasWebhook) && (
        <Card>
          <CardHeader
            title="Webhook tools"
            subtitle={
              isAdmin
                ? "Point the agent at your own API — no code required."
                : "Not available in the beta. Remove these to save the agent."
            }
            action={
              isAdmin && (
                <Button size="sm" onClick={addWebhook}>
                  <Sparkles className="h-3 w-3" /> Add
                </Button>
              )
            }
          />
          <div className="space-y-3">
            {!hasWebhook && (
              <p className="py-6 text-center text-xs text-[var(--text-dim)]">
                No webhook tools. Add one to let the agent look up or write data mid-call.
              </p>
            )}
            {config.tools.map((tool, index) =>
              tool.kind !== "webhook" ? null : (
                <div key={index} className="space-y-2 rounded-lg border bg-[var(--surface-2)] p-3">
                  <div className="flex gap-2">
                    <Input
                      value={tool.name}
                      onChange={(v) => updateTool(index, { name: v.replace(/[^a-z0-9_]/gi, "_") })}
                    />
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onChange(config.tools.filter((_, i) => i !== index))}
                    >
                      Remove
                    </Button>
                  </div>
                  <Textarea
                    rows={2}
                    value={tool.description}
                    onChange={(v) => updateTool(index, { description: v })}
                    placeholder="When should the agent call this?"
                  />
                  <Input
                    value={tool.url ?? ""}
                    onChange={(v) => updateTool(index, { url: v })}
                    placeholder="https://your-api.example.com/lookup"
                  />
                  <Input
                    value={tool.filler_phrase ?? ""}
                    onChange={(v) => updateTool(index, { filler_phrase: v || null })}
                    placeholder="Spoken while the tool runs, so the line does not go silent"
                  />
                </div>
              ),
            )}
          </div>
        </Card>
      )}
    </div>
  );
}
