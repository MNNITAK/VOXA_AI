-- The schema of every pre-W0-1 image: `Base.metadata.create_all` run on the
-- models as of 79ef884, with no alembic_version, plus the workspace those
-- images seeded at boot. Frozen output of that code, not hand-written: never
-- edit it to make a migration pass.

CREATE TABLE workspaces (
  id VARCHAR(36) NOT NULL,
  name VARCHAR(160) NOT NULL,
  industry VARCHAR(64) NOT NULL,
  api_key_hash VARCHAR(64),
  api_key_hint VARCHAR(16) NOT NULL,
  clerk_org_id VARCHAR(64),
  timezone VARCHAR(64) NOT NULL,
  rate_per_minute_usd FLOAT NOT NULL,
  monthly_minute_cap INTEGER,
  max_concurrent_calls INTEGER NOT NULL,
  is_active BOOLEAN NOT NULL,
  notes TEXT NOT NULL,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id)
);

CREATE UNIQUE INDEX ix_workspaces_clerk_org_id ON workspaces (clerk_org_id);

CREATE INDEX ix_workspaces_api_key_hash ON workspaces (api_key_hash);

CREATE TABLE users (
  id VARCHAR(36) NOT NULL,
  external_id VARCHAR(128) NOT NULL,
  email VARCHAR(320) NOT NULL,
  name VARCHAR(160) NOT NULL,
  is_platform_admin BOOLEAN NOT NULL,
  is_active BOOLEAN NOT NULL,
  last_seen_at TIMESTAMP WITH TIME ZONE,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (external_id)
);

CREATE INDEX ix_users_email ON users (email);

CREATE TABLE agents (
  id VARCHAR(36) NOT NULL,
  name VARCHAR(120) NOT NULL,
  description TEXT NOT NULL,
  config JSON NOT NULL,
  is_active BOOLEAN NOT NULL,
  version INTEGER NOT NULL,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  workspace_id VARCHAR(36) NOT NULL,
  PRIMARY KEY (id)
);

CREATE INDEX ix_agents_workspace_id ON agents (workspace_id);

CREATE INDEX ix_agents_active ON agents (is_active);

CREATE TABLE credentials (
  id VARCHAR(36) NOT NULL,
  provider VARCHAR(64) NOT NULL,
  label VARCHAR(120) NOT NULL,
  ciphertext TEXT NOT NULL,
  hint VARCHAR(32) NOT NULL,
  settings JSON NOT NULL,
  is_active BOOLEAN NOT NULL,
  last_verified_at TIMESTAMP WITH TIME ZONE,
  last_verify_ok BOOLEAN,
  last_verify_error TEXT,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (provider)
);

CREATE TABLE contacts (
  id VARCHAR(36) NOT NULL,
  phone_number VARCHAR(32) NOT NULL,
  name VARCHAR(160),
  email VARCHAR(255),
  company VARCHAR(160),
  tags JSON NOT NULL,
  fields JSON NOT NULL,
  stage VARCHAR(24) NOT NULL,
  source VARCHAR(64) NOT NULL,
  notes TEXT NOT NULL,
  do_not_call BOOLEAN NOT NULL,
  first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
  last_contacted_at TIMESTAMP WITH TIME ZONE,
  next_action_at TIMESTAMP WITH TIME ZONE,
  next_action TEXT NOT NULL,
  call_count INTEGER NOT NULL,
  last_call_id VARCHAR(36),
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  workspace_id VARCHAR(36) NOT NULL,
  PRIMARY KEY (id),
  CONSTRAINT uq_contact_identity UNIQUE (workspace_id, phone_number)
);

CREATE INDEX ix_contacts_next_action ON contacts (next_action_at);

CREATE INDEX ix_contacts_workspace_id ON contacts (workspace_id);

CREATE INDEX ix_contacts_last_contacted ON contacts (workspace_id, last_contacted_at);

CREATE INDEX ix_contacts_stage ON contacts (workspace_id, stage);

CREATE TABLE provider_profiles (
  id VARCHAR(36) NOT NULL,
  name VARCHAR(120) NOT NULL,
  modality VARCHAR(16) NOT NULL,
  chain JSON NOT NULL,
  is_default BOOLEAN NOT NULL,
  description TEXT NOT NULL,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id)
);

CREATE INDEX ix_profiles_modality ON provider_profiles (modality);

CREATE TABLE phone_numbers (
  id VARCHAR(36) NOT NULL,
  e164 VARCHAR(32) NOT NULL,
  label VARCHAR(120) NOT NULL,
  agent_id VARCHAR(36),
  inbound_enabled BOOLEAN NOT NULL,
  outbound_caller_id BOOLEAN NOT NULL,
  provider VARCHAR(64) NOT NULL,
  sip_trunk_id VARCHAR(64),
  monthly_cost_usd FLOAT NOT NULL,
  is_active BOOLEAN NOT NULL,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  workspace_id VARCHAR(36) NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (e164),
  FOREIGN KEY(agent_id) REFERENCES agents (id)
);

CREATE INDEX ix_numbers_workspace_active ON phone_numbers (workspace_id, is_active);

CREATE INDEX ix_phone_numbers_workspace_id ON phone_numbers (workspace_id);

CREATE TABLE campaigns (
  id VARCHAR(36) NOT NULL,
  name VARCHAR(160) NOT NULL,
  agent_id VARCHAR(36) NOT NULL,
  status VARCHAR(16) NOT NULL,
  concurrency INTEGER NOT NULL,
  max_attempts INTEGER NOT NULL,
  retry_delay_minutes INTEGER NOT NULL,
  calling_window VARCHAR(32),
  scheduled_at TIMESTAMP WITH TIME ZONE,
  overrides JSON NOT NULL,
  total_contacts INTEGER NOT NULL,
  completed_contacts INTEGER NOT NULL,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  workspace_id VARCHAR(36) NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(agent_id) REFERENCES agents (id)
);

CREATE INDEX ix_campaigns_workspace_id ON campaigns (workspace_id);

CREATE TABLE calls (
  id VARCHAR(36) NOT NULL,
  agent_id VARCHAR(36),
  campaign_id VARCHAR(36),
  contact_id VARCHAR(36),
  direction VARCHAR(16) NOT NULL,
  status VARCHAR(24) NOT NULL,
  phone_number VARCHAR(32),
  room_name VARCHAR(128),
  scheduled_at TIMESTAMP WITH TIME ZONE,
  started_at TIMESTAMP WITH TIME ZONE,
  answered_at TIMESTAMP WITH TIME ZONE,
  ended_at TIMESTAMP WITH TIME ZONE,
  duration_s FLOAT NOT NULL,
  transcript JSON NOT NULL,
  events JSON NOT NULL,
  summary TEXT,
  outcome VARCHAR(32) NOT NULL,
  sentiment VARCHAR(16) NOT NULL,
  extracted JSON NOT NULL,
  recording_path VARCHAR(512),
  error TEXT,
  metrics JSON NOT NULL,
  cost_total FLOAT NOT NULL,
  cost_breakdown JSON NOT NULL,
  avg_latency_ms FLOAT NOT NULL,
  turns INTEGER NOT NULL,
  interruptions INTEGER NOT NULL,
  providers_used JSON NOT NULL,
  language VARCHAR(16),
  variables JSON NOT NULL,
  call_metadata JSON NOT NULL,
  attempt INTEGER NOT NULL,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  workspace_id VARCHAR(36) NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(agent_id) REFERENCES agents (id),
  FOREIGN KEY(campaign_id) REFERENCES campaigns (id)
);

CREATE INDEX ix_calls_campaign ON calls (campaign_id);

CREATE INDEX ix_calls_contact_id ON calls (contact_id);

CREATE INDEX ix_calls_workspace_id ON calls (workspace_id);

CREATE INDEX ix_calls_status ON calls (status);

CREATE INDEX ix_calls_started ON calls (started_at);

CREATE INDEX ix_calls_agent ON calls (agent_id);

CREATE TABLE campaign_contacts (
  id VARCHAR(36) NOT NULL,
  campaign_id VARCHAR(36) NOT NULL,
  contact_id VARCHAR(36),
  phone_number VARCHAR(32) NOT NULL,
  name VARCHAR(160),
  variables JSON NOT NULL,
  status VARCHAR(24) NOT NULL,
  attempts INTEGER NOT NULL,
  last_call_id VARCHAR(36),
  next_attempt_at TIMESTAMP WITH TIME ZONE,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE
);

CREATE INDEX ix_contacts_next_attempt ON campaign_contacts (next_attempt_at);

CREATE INDEX ix_contacts_campaign_status ON campaign_contacts (campaign_id, status);

CREATE INDEX ix_campaign_contacts_contact_id ON campaign_contacts (contact_id);

CREATE TABLE vad_sessions (
  id VARCHAR(36) NOT NULL,
  call_id VARCHAR(36) NOT NULL,
  agent_id VARCHAR(36),
  format_version INTEGER NOT NULL,
  algorithm VARCHAR(64) NOT NULL,
  config_version INTEGER NOT NULL,
  config JSON NOT NULL,
  frame_ms FLOAT NOT NULL,
  frame_count INTEGER NOT NULL,
  started_epoch FLOAT NOT NULL,
  dropped_chunks INTEGER NOT NULL,
  summary JSON NOT NULL,
  issues JSON NOT NULL,
  created_at TIMESTAMP WITH TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
  workspace_id VARCHAR(36) NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(call_id) REFERENCES calls (id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX ix_vad_sessions_call_id ON vad_sessions (call_id);

CREATE INDEX ix_vad_sessions_agent ON vad_sessions (agent_id);

CREATE INDEX ix_vad_sessions_agent_id ON vad_sessions (agent_id);

CREATE INDEX ix_vad_sessions_workspace_id ON vad_sessions (workspace_id);

CREATE TABLE vad_chunks (
  id VARCHAR(36) NOT NULL,
  call_id VARCHAR(36) NOT NULL,
  seq INTEGER NOT NULL,
  frame_count INTEGER NOT NULL,
  start_ms FLOAT NOT NULL,
  frame_ms FLOAT NOT NULL,
  codec VARCHAR(32) NOT NULL,
  payload BYTEA NOT NULL,
  PRIMARY KEY (id),
  CONSTRAINT uq_vad_chunk_call_seq UNIQUE (call_id, seq),
  FOREIGN KEY(call_id) REFERENCES calls (id) ON DELETE CASCADE
);

CREATE INDEX ix_vad_chunks_call_id ON vad_chunks (call_id);

CREATE INDEX ix_vad_chunks_call_start ON vad_chunks (call_id, start_ms);

INSERT INTO workspaces (id, name, industry, api_key_hint, timezone, rate_per_minute_usd,
  max_concurrent_calls, is_active, notes, created_at, updated_at)
VALUES ('default', 'Default', '', '', 'UTC', 0.045, 5, true,
  'Created automatically. Existing data belongs to this workspace.',
  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);
