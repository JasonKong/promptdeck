-- promptdeck schema for SQLite (design 03, sections 2.2 and 7.2).
-- JSON is text, times are ISO 8601 text with a Z suffix, money is a decimal string.

CREATE TABLE prompts (
  id TEXT PRIMARY KEY,
  namespace TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  archived INTEGER NOT NULL DEFAULT 0,
  archived_at TEXT,
  archived_by TEXT,
  archive_reason TEXT,
  active_version INTEGER,
  shadow_version INTEGER,
  shadow_sample_rate REAL,
  shadow_until TEXT,
  shadow_max_per_day INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (namespace, name)
);

CREATE TABLE prompt_versions (
  id TEXT PRIMARY KEY,
  prompt_id TEXT NOT NULL REFERENCES prompts (id),
  version INTEGER NOT NULL CHECK (version >= 1),
  body TEXT NOT NULL,
  variables TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  change_note TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  base_version INTEGER,
  source TEXT NOT NULL CHECK (source IN ('api', 'cli', 'import', 'restore')),
  UNIQUE (prompt_id, version),
  UNIQUE (prompt_id, sha256)
);

CREATE TABLE activations (
  id TEXT PRIMARY KEY,
  prompt_id TEXT NOT NULL REFERENCES prompts (id),
  from_version INTEGER,
  to_version INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('publish', 'activate', 'rollback', 'restore', 'override')),
  reason TEXT NOT NULL,
  actor TEXT NOT NULL,
  eval_result_id TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX activations_prompt ON activations (prompt_id, created_at);

CREATE TABLE eval_results (
  id TEXT PRIMARY KEY,
  prompt_id TEXT REFERENCES prompts (id),
  prompt_name TEXT NOT NULL,
  candidate_version INTEGER,
  candidate_sha256 TEXT NOT NULL,
  baseline_version INTEGER,
  baseline_sha256 TEXT,
  baseline_reused_from TEXT,
  suite_id TEXT NOT NULL,
  suite_version TEXT NOT NULL,
  rule TEXT NOT NULL,
  score REAL,
  baseline_score REAL,
  tolerance REAL NOT NULL,
  min_score REAL NOT NULL,
  decision TEXT NOT NULL CHECK (
    decision IN ('accept', 'reject', 'insufficient', 'aborted_cost_cap', 'error')
  ),
  reasons TEXT NOT NULL,
  warnings TEXT NOT NULL,
  cost_usd TEXT NOT NULL,
  baseline_cost_usd TEXT NOT NULL,
  metered_usd TEXT NOT NULL,
  model_ids TEXT NOT NULL,
  dry_run INTEGER NOT NULL,
  imported INTEGER NOT NULL,
  actor TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL,
  summary TEXT NOT NULL
);
CREATE INDEX eval_results_prompt ON eval_results (prompt_name, finished_at);
CREATE INDEX eval_results_sha ON eval_results (candidate_sha256, suite_id);

CREATE TABLE eval_case_results (
  eval_result_id TEXT NOT NULL REFERENCES eval_results (id),
  side TEXT NOT NULL CHECK (side IN ('candidate', 'baseline')),
  case_id TEXT NOT NULL,
  trial INTEGER NOT NULL,
  passed INTEGER NOT NULL,
  score REAL NOT NULL,
  critical INTEGER NOT NULL,
  cost_usd TEXT NOT NULL,
  error TEXT,
  detail TEXT,
  PRIMARY KEY (eval_result_id, side, case_id, trial)
);

CREATE TABLE shadow_observations (
  id TEXT PRIMARY KEY,
  prompt_id TEXT NOT NULL REFERENCES prompts (id),
  active_version INTEGER NOT NULL,
  candidate_version INTEGER NOT NULL,
  subject_ref TEXT NOT NULL,
  verdict TEXT NOT NULL,
  active_summary TEXT NOT NULL,
  candidate_summary TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX shadow_observations_prompt ON shadow_observations (prompt_id, candidate_version, created_at);

CREATE TABLE variable_usage (
  prompt_id TEXT NOT NULL REFERENCES prompts (id),
  consumer TEXT NOT NULL,
  variable_names TEXT NOT NULL,
  last_version INTEGER NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  renders INTEGER NOT NULL,
  PRIMARY KEY (prompt_id, consumer, variable_names)
);

CREATE TABLE audit_events (
  id TEXT PRIMARY KEY,
  seq INTEGER NOT NULL UNIQUE,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  prompt_name TEXT,
  detail TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);

-- PD-MOD-1 and section 11: versions and audit events never change once written.
CREATE TRIGGER prompt_versions_no_update BEFORE UPDATE ON prompt_versions
BEGIN SELECT RAISE(ABORT, 'immutable'); END;
CREATE TRIGGER prompt_versions_no_delete BEFORE DELETE ON prompt_versions
BEGIN SELECT RAISE(ABORT, 'immutable'); END;
CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'immutable'); END;
CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'immutable'); END;
