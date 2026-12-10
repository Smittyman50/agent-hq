-- The sentry's own database role (docs/sentry.md): it reads only the columns its rules need
-- from Agent HQ's tables, never a credential column, and writes only its own tables.
--
-- Agent HQ creates this role itself when you start the sentry on Reports -> Sentry. Run this
-- file only when its database account can't create roles, or when you run the sentry
-- yourself: once, as the database's owner, with a password of your choice:
--
--   psql "<Agent HQ's database URL>" -v sentry_password="'<password>'" -f deploy/sentry/roles.sql
--
-- (with the Postgres from deploy/infra: cd deploy/infra; docker compose exec -T postgres
-- psql -U agent_hq -d agent_hq -v sentry_password="'<password>'" < ../sentry/roles.sql).
-- Running it again is safe. Keep it in step with GRANTS in backend/app/sentry/roles.py.

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ahq_sentry') THEN
    CREATE ROLE ahq_sentry LOGIN;
  END IF;
END $$;

ALTER ROLE ahq_sentry WITH LOGIN PASSWORD :sentry_password NOSUPERUSER NOCREATEDB NOCREATEROLE;
DO $$ BEGIN EXECUTE format('GRANT CONNECT ON DATABASE %I TO ahq_sentry', current_database()); END $$;
GRANT USAGE ON SCHEMA public TO ahq_sentry;
REVOKE CREATE ON SCHEMA public FROM ahq_sentry;

-- What it watches: read only.
GRANT SELECT ON toolcalllog, configchange TO ahq_sentry;
GRANT SELECT (id, text, source, scope, thread_id, created_by, source_job_id, updated_at, invalidated_at)
  ON memory TO ahq_sentry;
GRANT SELECT (id, source_id, collection_id, path, title, text, hash, updated_at) ON knowledgedoc TO ahq_sentry;
GRANT SELECT (id, collection_id, kind, name, url, obsidian) ON knowledgesource TO ahq_sentry;
GRANT SELECT (id, name, enabled, auto_recall, own_content) ON knowledgecollection TO ahq_sentry;
GRANT SELECT (id, name, is_subagent, parent_agent_id, spawned_by_job_id, created_at, updated_at,
  retired, subagent_mode, subagent_limits) ON agentdef TO ahq_sentry;
GRANT SELECT (id, kind, origin_thread_id, requester_agent_id, assignee_agent_id, attempts, created_at)
  ON job TO ahq_sentry;
GRANT SELECT (agent_id, status, decided_at, expires_at, "grant") ON subagentrequest TO ahq_sentry;
GRANT SELECT (agent_id, at, input_tokens, output_tokens) ON usagerecord TO ahq_sentry;

-- Its settings: read only (you change them on Reports -> Sentry).
GRANT SELECT ON sentrysetting TO ahq_sentry;

-- Its own records.
GRANT SELECT, INSERT, UPDATE, DELETE ON sentryfinding TO ahq_sentry;
GRANT USAGE, SELECT ON SEQUENCE sentryfinding_id_seq TO ahq_sentry;
GRANT SELECT, INSERT, UPDATE ON sentrystate TO ahq_sentry;
