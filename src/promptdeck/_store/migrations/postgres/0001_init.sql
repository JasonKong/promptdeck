-- promptdeck schema for Postgres (design 03, sections 2.2 and 7.3). The search path is the
-- store's schema (`promptdeck` by default), so names here are unqualified.

CREATE TABLE prompts (
  id text PRIMARY KEY,
  namespace text NOT NULL,
  name text NOT NULL,
  description text NOT NULL DEFAULT '',
  archived boolean NOT NULL DEFAULT false,
  archived_at timestamptz,
  archived_by text,
  archive_reason text,
  active_version integer,
  shadow_version integer,
  shadow_sample_rate double precision,
  shadow_until timestamptz,
  shadow_max_per_day integer,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  UNIQUE (namespace, name)
);

CREATE TABLE prompt_versions (
  id text PRIMARY KEY,
  prompt_id text NOT NULL REFERENCES prompts (id),
  version integer NOT NULL CHECK (version >= 1),
  body text NOT NULL,
  -- Canonical JSON text, not jsonb: the content hash covers these exact bytes (section 2.3).
  variables text NOT NULL,
  sha256 text NOT NULL,
  change_note text NOT NULL,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL,
  base_version integer,
  source text NOT NULL CHECK (source IN ('api', 'cli', 'import', 'restore')),
  UNIQUE (prompt_id, version),
  UNIQUE (prompt_id, sha256)
);

CREATE TABLE activations (
  id text PRIMARY KEY,
  prompt_id text NOT NULL REFERENCES prompts (id),
  from_version integer,
  to_version integer NOT NULL,
  kind text NOT NULL CHECK (kind IN ('publish', 'activate', 'rollback', 'restore', 'override')),
  reason text NOT NULL,
  actor text NOT NULL,
  eval_result_id text,
  created_at timestamptz NOT NULL
);
CREATE INDEX activations_prompt ON activations (prompt_id, created_at);

CREATE TABLE eval_results (
  id text PRIMARY KEY,
  prompt_id text REFERENCES prompts (id),
  prompt_name text NOT NULL,
  candidate_version integer,
  candidate_sha256 text NOT NULL,
  baseline_version integer,
  baseline_sha256 text,
  baseline_reused_from text,
  suite_id text NOT NULL,
  suite_version text NOT NULL,
  rule text NOT NULL,
  score double precision,
  baseline_score double precision,
  tolerance double precision NOT NULL,
  min_score double precision NOT NULL,
  decision text NOT NULL CHECK (
    decision IN ('accept', 'reject', 'insufficient', 'aborted_cost_cap', 'error')
  ),
  reasons jsonb NOT NULL,
  warnings jsonb NOT NULL,
  cost_usd numeric(12, 6) NOT NULL,
  baseline_cost_usd numeric(12, 6) NOT NULL,
  metered_usd numeric(12, 6) NOT NULL,
  model_ids jsonb NOT NULL,
  dry_run boolean NOT NULL,
  imported boolean NOT NULL,
  actor text NOT NULL,
  started_at timestamptz NOT NULL,
  finished_at timestamptz NOT NULL,
  summary jsonb NOT NULL
);
CREATE INDEX eval_results_prompt ON eval_results (prompt_name, finished_at);
CREATE INDEX eval_results_sha ON eval_results (candidate_sha256, suite_id);

CREATE TABLE eval_case_results (
  eval_result_id text NOT NULL REFERENCES eval_results (id),
  side text NOT NULL CHECK (side IN ('candidate', 'baseline')),
  case_id text NOT NULL,
  trial integer NOT NULL,
  passed boolean NOT NULL,
  score double precision NOT NULL,
  critical boolean NOT NULL,
  cost_usd numeric(12, 6) NOT NULL,
  error text,
  detail text CHECK (detail IS NULL OR octet_length(detail) <= 16384),
  PRIMARY KEY (eval_result_id, side, case_id, trial)
);

CREATE TABLE shadow_observations (
  id text PRIMARY KEY,
  prompt_id text NOT NULL REFERENCES prompts (id),
  active_version integer NOT NULL,
  candidate_version integer NOT NULL,
  subject_ref text NOT NULL,
  verdict text NOT NULL,
  active_summary jsonb NOT NULL,
  candidate_summary jsonb NOT NULL,
  created_at timestamptz NOT NULL
);
CREATE INDEX shadow_observations_prompt
  ON shadow_observations (prompt_id, candidate_version, created_at);

CREATE TABLE variable_usage (
  prompt_id text NOT NULL REFERENCES prompts (id),
  consumer text NOT NULL,
  variable_names text NOT NULL,
  last_version integer NOT NULL,
  first_seen_at timestamptz NOT NULL,
  last_seen_at timestamptz NOT NULL,
  renders integer NOT NULL,
  PRIMARY KEY (prompt_id, consumer, variable_names)
);

CREATE TABLE audit_events (
  id text PRIMARY KEY,
  seq bigint NOT NULL UNIQUE,
  at timestamptz NOT NULL,
  actor text NOT NULL,
  action text NOT NULL,
  prompt_name text,
  -- Canonical JSON text, not jsonb: the audit chain hashes these exact bytes (PD-AUD-2).
  detail text NOT NULL,
  prev_hash text NOT NULL,
  hash text NOT NULL
);

-- PD-MOD-1 and section 11: versions and audit events never change once written.
CREATE FUNCTION promptdeck_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'immutable: % on % is not allowed', TG_OP, TG_TABLE_NAME;
END;
$$;
CREATE TRIGGER prompt_versions_immutable BEFORE UPDATE OR DELETE ON prompt_versions
  FOR EACH ROW EXECUTE FUNCTION promptdeck_immutable();
CREATE TRIGGER audit_events_immutable BEFORE UPDATE OR DELETE ON audit_events
  FOR EACH ROW EXECUTE FUNCTION promptdeck_immutable();
