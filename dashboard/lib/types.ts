/**
 * Types mirroring the control-plane API.
 *
 * Kept deliberately thin: agent configuration is deep and evolves in Python,
 * so `AgentConfig` is structurally typed rather than exhaustively enumerated.
 * The form renders against `/meta/defaults`, which means a new backend field
 * appears in the UI without a type change here.
 */

export type Modality = "stt" | "tts" | "llm";

export interface EnumOption {
  value: string;
  label: string;
}

export interface Language {
  code: string;
  name: string;
  native_name: string;
  base: string;
  flag: string;
  rtl: boolean;
  preferred_stt: string[];
  preferred_tts: string[];
}

export interface ProviderLink {
  provider: string;
  model: string | null;
  timeout_ms: number;
  max_retries: number;
  options: Record<string, unknown>;
  enabled: boolean;
}

export interface ProviderChain {
  links: ProviderLink[];
  breaker_cooldown_s: number;
  breaker_threshold: number;
  sticky_failover: boolean;
}

export interface AgentConfig {
  name: string;
  description: string;
  system_prompt: string;
  role: string;
  personality: string;
  goal: string;
  conversation_instructions: string;
  speaking_style: string;
  response_length: string;
  first_message: string;
  wait_for_greeting: boolean;
  voicemail_message: string;
  end_call_message: string;
  temperature: number;
  max_tokens: number;
  language: {
    input_language: string;
    output_language: string;
    auto_detect: boolean;
    detect_candidates: string[];
    translation_mode: string;
    accent: string | null;
    locale: string | null;
    switch_providers_on_detect: boolean;
  };
  voice: {
    voice_id: string | null;
    voice_name: string | null;
    speed: number;
    stability: number;
    similarity: number;
    expressiveness: number;
    temperature: number;
    streaming: boolean;
    sample_rate: number;
  };
  barge_in: {
    enabled: boolean;
    sensitivity: number;
    min_speech_ms: number;
    min_words: number;
    backchannel_phrases: string[];
    stop_playback: boolean;
    keep_interrupted_text: boolean;
  };
  turn_detection: {
    silence_ms: number;
    incomplete_sentence_silence_ms: number;
    max_turn_ms: number;
    silence_timeout_ms: number;
    max_silence_prompts: number;
    silence_prompts: string[];
    response_delay_ms: number;
  };
  stt: ProviderChain;
  tts: ProviderChain;
  llm: ProviderChain;
  tools: ToolConfig[];
  capture_fields: CaptureField[];
  /** Connector tools the agent may use with callers. */
  third_party_tools: string[];
  caller_actions: CallerActions;
  max_call_duration_s: number;
  transfer_number: string | null;
  record_call: boolean;
  variables: Record<string, string>;
  [key: string]: unknown;
}

/** `core.config.schemas.CallerActionsConfig`. */
export interface CallerActions {
  /** 0 is Monday. */
  booking_days: number[];
  booking_opens: string;
  booking_closes: string;
  booking_minutes: number;
  bookings_per_day: number;
  payment_description: string;
  payment_limit_rupees: number | null;
}

export interface ToolConfig {
  name: string;
  description: string;
  parameters: Array<{
    name: string;
    type: string;
    description: string;
    required: boolean;
    enum?: string[] | null;
  }>;
  kind: "builtin" | "webhook" | "connector";
  url: string | null;
  headers: Record<string, string>;
  timeout_ms: number;
  filler_phrase: string | null;
  enabled: boolean;
}

export interface Agent {
  id: string;
  name: string;
  description: string;
  config: AgentConfig;
  is_active: boolean;
  version: number;
  created_at: string;
  updated_at: string;
  /** False when a modality has no configured credential at all — the agent
   *  would connect a call and then sit in silence. */
  ready: boolean;
  missing_credentials: Record<string, string[]>;
  /** Admins only: it works, but something it relies on has no backup. */
  warnings?: ServiceWarning[];
}

export interface CaptureField {
  name: string;
  label: string;
  type: string;
  description: string;
  options: string[];
  required: boolean;
  maps_to: string;
}

export interface Contact {
  id: string;
  phone_number: string;
  name: string | null;
  email: string | null;
  company: string | null;
  tags: string[];
  /** Values captured off calls, keyed by the agent's capture_fields. */
  fields: Record<string, unknown>;
  stage: string;
  source: string;
  notes: string;
  do_not_call: boolean;
  first_seen_at: string;
  last_contacted_at: string | null;
  next_action_at: string | null;
  next_action: string;
  call_count: number;
  last_call_id: string | null;
}

export interface ContactCall {
  id: string;
  direction: string;
  status: string;
  outcome: string;
  sentiment: string;
  summary: string | null;
  duration_s: number;
  started_at: string | null;
  ended_at: string | null;
  agent_id: string | null;
  extracted: Record<string, unknown>;
  turns: number;
}

export interface ContactDetail extends Contact {
  calls: ContactCall[];
  /** Field labels from the agents that called, so the UI never shows raw keys. */
  field_schema: Array<{ name: string; label: string; type: string; options: string[] }>;
}

export interface Pipeline {
  stages: Record<string, number>;
  total: number;
  awaiting_follow_up: number;
}

export interface PhoneNumber {
  id: string;
  e164: string;
  label: string;
  agent_id: string | null;
  inbound_enabled: boolean;
  outbound_caller_id: boolean;
  provider: string;
  sip_trunk_id: string | null;
  monthly_cost_usd: number;
  is_active: boolean;
  created_at: string;
}

export interface AgentTemplate {
  id: string;
  name: string;
  industry: string;
  tagline: string;
  description: string;
  icon: string;
  setup_questions: Array<{
    key: string;
    label: string;
    placeholder?: string;
    required: boolean;
    help?: string;
    /** Render a textarea. Set on questions whose honest answer is a paragraph. */
    multiline?: boolean;
  }>;
  captures: string[];
}

export interface ProviderInfo {
  id: string;
  name: string;
  modality: Modality;
  models: string[];
  supports_streaming: boolean;
  supports_realtime: boolean;
  supports_language_detection: boolean;
  supports_tools: boolean;
  supports_voice_listing: boolean;
  credential_keys: string[];
  docs_url: string;
  pricing: Record<
    string,
    {
      per_1m_input_tokens: number;
      per_1m_output_tokens: number;
      per_1k_characters: number;
      per_audio_minute: number;
    }
  >;
}

export interface CredentialStatus {
  provider: string;
  name: string;
  modalities: string[];
  configured: boolean;
  hint: string | null;
  label: string | null;
  verified: boolean | null;
  verified_at: string | null;
  error: string | null;
  env_fallback_keys: string[];
  docs_url: string;
  /** Options this provider needs with its key, and their values. Never secret. */
  option_names: string[];
  settings: Record<string, unknown>;
}

export interface Call {
  id: string;
  agent_id: string | null;
  campaign_id: string | null;
  direction: string;
  status: string;
  phone_number: string | null;
  room_name: string | null;
  scheduled_at: string | null;
  started_at: string | null;
  ended_at: string | null;
  duration_s: number;
  summary: string | null;
  outcome: string;
  sentiment: string;
  cost_total: number;
  avg_latency_ms: number;
  turns: number;
  interruptions: number;
  language: string | null;
  attempt: number;
  error: string | null;
  created_at: string;
}

/** A daily limit that stops a call. */
export interface LimitReached {
  meter: "calls" | "minutes" | "usd";
  used: number;
  limit: number;
  resets_at: string;
}

/** Why a call was not made, or will not be. The codes have words under `b6.reasons`. */
export interface Why {
  kind: "put_off" | "waiting" | "refused" | "failed";
  codes: string[];
  retry_at: string | null;
  limits: LimitReached[];
}

export interface TranscriptEntry {
  speaker: "agent" | "user" | "system" | "tool";
  text: string;
  timestamp: number;
  interrupted: boolean;
  language: string | null;
  provider: string | null;
  latency_ms: number | null;
  confidence: number | null;
  tool_name: string | null;
}

export interface CallDetail extends Call {
  transcript: TranscriptEntry[];
  events: LiveEvent[];
  metrics: CallMetrics;
  cost_breakdown: Record<string, number>;
  providers_used: Record<string, string>;
  extracted: Record<string, unknown>;
  variables: Record<string, unknown>;
  recording_path: string | null;
  why: Why | null;
}

export interface CallMetrics {
  call_id?: string;
  duration_s?: number;
  turns?: number;
  interruptions?: number;
  failovers?: Record<string, number>;
  latency?: {
    avg_response_ms: number;
    p50_response_ms: number;
    p95_response_ms: number;
    max_response_ms: number;
    avg_llm_ttft_ms: number;
    avg_tts_ttfb_ms: number;
  };
  tokens?: { prompt: number; completion: number };
  cost?: Record<string, number>;
  turn_detail?: Array<Record<string, number | string | boolean>>;
  providers?: Record<string, string>;
}

export interface LiveEvent {
  type: string;
  timestamp: number;
  session_id: string;
  data: Record<string, unknown>;
}

export interface LiveCall {
  call_id: string;
  snapshot: {
    call_id?: string;
    state?: string;
    status?: string;
    agent?: string;
    phone_number?: string;
    duration_s?: number;
    language?: string;
    turns?: number;
    providers?: Record<string, string | null>;
    model?: string | null;
    metrics?: CallMetrics;
    transcript?: TranscriptEntry[];
  };
  events: LiveEvent[];
  started_at: number;
  updated_at: number;
}

export interface AnalyticsOverview {
  window_days: number;
  calls_total: number;
  calls_today: number;
  calls_connected: number;
  connect_rate: number;
  success_rate: number;
  avg_duration_s: number;
  avg_latency_ms: number;
  total_minutes: number;
  total_cost: number;
  cost_per_call: number;
  cost_per_minute: number;
  total_turns: number;
  interruptions: number;
  active_agents: number;
  live_calls: number;
}

export interface TimeseriesPoint {
  date: string;
  calls: number;
  cost: number;
  avg_duration_s: number;
  avg_latency_ms: number;
  connected: number;
}

export interface BreakerSnapshot {
  key: string;
  health: string;
  is_open: boolean;
  consecutive_failures: number;
  total_calls: number;
  total_failures: number;
  success_rate: number;
  avg_latency_ms: number;
  last_error: string | null;
  last_success_at: number | null;
}

export interface ChainTestResult {
  modality: string;
  results: Array<{
    rank: number;
    role: string;
    provider: string;
    model: string | null;
    enabled: boolean;
    ok?: boolean;
    latency_ms?: number;
    error?: string;
    sample?: string;
    audio_ms?: number;
    audio_bytes?: number;
  }>;
  healthy_links: number;
  total_links: number;
  resilient: boolean;
  effective_primary: string | null;
}

export interface Campaign {
  id: string;
  name: string;
  agent_id: string;
  status: string;
  concurrency: number;
  max_attempts: number;
  retry_delay_minutes: number;
  calling_window: string | null;
  scheduled_at: string | null;
  total_contacts: number;
  completed_contacts: number;
  created_at: string;
}

export interface Voice {
  id: string;
  name: string;
  provider: string;
  languages: string[];
  gender: string | null;
  accent: string | null;
  description: string;
  preview_url: string | null;
}

export interface UsageMeter {
  used: number;
  /** `null`: not limited. */
  limit: number | null;
}

/**
 * `GET /usage` (§12), the caps in §6.7. The day is the IST calendar day the
 * ledger counts.
 */
export interface Usage {
  day: string;
  resets_at: string;
  trust_level: "sandbox" | "approved" | "suspended";
  dialing_paused: boolean;
  classes: Array<{
    /** Calls to yourself, other sandbox use (browser calls, drafts), third parties. */
    id: "self" | "sandbox" | "third_party";
    calls: UsageMeter;
    minutes: UsageMeter;
    usd: UsageMeter;
    /** Meters that leave no room for another call today. */
    reached: LimitReached["meter"][];
  }>;
}

/** The words are under `warnings` in messages/*.json. */
export interface ServiceWarning {
  code: string;
  provider: string;
  language: string;
}

export interface SystemHealth {
  status: "ok" | "degraded";
  environment: string;
  problems: string[];
  /** Admins only: nothing is broken, but a single failure would end calls. */
  warnings?: ServiceWarning[];
  livekit_configured: boolean;
  sip_configured: boolean;
  master_key_set: boolean;
  auth_mode: "none" | "stub" | "clerk";
  providers_registered: Record<string, number>;
}

export interface Paginated<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}


/* ------------------------------------------------------------------ */
/*  VAD debugger                                                       */
/* ------------------------------------------------------------------ */

/** Exactly the parameters the detector was deciding with on this call. */
export interface VadConfig {
  algorithm: string;
  config_version: number;
  sample_rate: number;
  frame_ms: number;
  start_ratio: number;
  continue_ratio: number;
  min_energy: number;
  onset_frames: number;
  hangover_frames: number;
  hangover_ms: number;
  noise_window_frames: number;
  noise_percentile: number;
  noise_alpha_down: number;
  noise_alpha_up: number;
  sensitivity: number;
}

/**
 * One point on a chart.
 *
 * Keys are terse because there are up to 2,000 of them per response and the
 * names would otherwise dominate the payload. Bucketed points carry the `_min`
 * / `_max` / `*_fail` extras; raw 20ms frames do not.
 */
export interface VadPoint {
  i: number;
  /** Milliseconds since the first audio frame of the call. */
  t: number;
  e: number;
  nf: number;
  snr: number;
  /** The threshold actually in force - start_ratio or continue_ratio. */
  r: number;
  sa: boolean;
  s1: boolean;
  s0: boolean;
  ag: boolean;
  cs: number;
  cq: number;
  st: "quiet" | "starting" | "speaking" | "stopping";
  ep?: boolean;
  sp?: boolean;
  sc?: boolean;
  n?: number;
  e_min?: number;
  e_max?: number;
  snr_min?: number;
  snr_max?: number;
  ep_fail?: number;
  sp_fail?: number;
}

export interface VadIssue {
  kind: string;
  start_ms: number;
  end_ms: number;
  title: string;
  detail: string;
  severity: "info" | "warn" | "danger";
}

export interface VadOverview {
  call_id: string;
  available: boolean;
  agent_id?: string | null;
  algorithm?: string;
  config_version?: number;
  config?: VadConfig;
  frame_ms?: number;
  frame_count?: number;
  /** Epoch seconds of frame 0 - the anchor that puts transcript lines on the
   *  same axis as VAD frames without guessing. */
  started_epoch?: number;
  dropped_chunks?: number;
  summary?: Record<string, number>;
  issues?: VadIssue[];
}

export interface VadSeries {
  call_id: string;
  from_ms: number | null;
  to_ms: number | null;
  frame_ms: number;
  config: VadConfig;
  resolution_ms: number;
  /** False when the window was small enough to return raw 20ms frames. */
  bucketed: boolean;
  bucket_frames?: number;
  points: VadPoint[];
}

export interface VadSegment {
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  frames: number;
  peak_energy: number;
  median_energy: number;
  mean_snr: number;
  agent_audible_frames: number;
  agent_overlap: number;
  open: boolean;
}

export interface Me {
  user: { id: string; email: string; name: string } | null;
  is_platform_admin: boolean;
  workspace: { id: string; name: string; trust_level: string | null; timezone: string | null };
  personal_agent_id: string | null;
  allowed_dial_prefixes: string[];
}
