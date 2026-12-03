-- Database roles (design 03, section 7.4). Roles are cluster-wide; this file creates them when the
-- migrating user may, and grants on the current schema. No role gets UPDATE or DELETE on
-- prompt_versions or audit_events. A user without CREATEROLE skips the roles with a notice.

DO $$
DECLARE
  may_create boolean;
  schema_name text := current_schema();
BEGIN
  SELECT rolsuper OR rolcreaterole INTO may_create FROM pg_roles WHERE rolname = current_user;
  IF NOT may_create THEN
    RAISE NOTICE 'promptdeck: % may not create roles; skipping section 7.4 grants', current_user;
    RETURN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'promptdeck_reader') THEN
    CREATE ROLE promptdeck_reader NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'promptdeck_publisher') THEN
    CREATE ROLE promptdeck_publisher NOLOGIN;
  END IF;

  EXECUTE format('GRANT USAGE ON SCHEMA %I TO promptdeck_reader, promptdeck_publisher', schema_name);
  EXECUTE format(
    'GRANT SELECT ON ALL TABLES IN SCHEMA %I TO promptdeck_reader, promptdeck_publisher', schema_name
  );
  -- Readers (runners, workers) record usage and shadow observations, nothing else.
  EXECUTE format(
    'GRANT INSERT, UPDATE ON %I.variable_usage TO promptdeck_reader, promptdeck_publisher',
    schema_name
  );
  EXECUTE format(
    'GRANT INSERT ON %I.shadow_observations TO promptdeck_reader, promptdeck_publisher',
    schema_name
  );
  -- Publishers add versions, activations, gate results and audit events, and move pointers.
  EXECUTE format(
    'GRANT INSERT ON %I.prompt_versions, %I.activations, %I.eval_results, %I.eval_case_results,'
    ' %I.audit_events, %I.prompts TO promptdeck_publisher',
    schema_name, schema_name, schema_name, schema_name, schema_name, schema_name
  );
  EXECUTE format(
    'GRANT UPDATE (active_version, shadow_version, shadow_sample_rate, shadow_until,'
    ' shadow_max_per_day, archived, archived_at, archived_by, archive_reason, updated_at)'
    ' ON %I.prompts TO promptdeck_publisher',
    schema_name
  );
END;
$$;
