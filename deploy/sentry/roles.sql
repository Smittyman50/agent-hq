-- The sentry's own database role (docs/sentry.md): it reads only the columns its rules need
-- from Agent HQ's tables, never a credential column, and writes only its own tables.
--
-- Run it once Agent HQ has started on a version with the sentry (so its tables exist), as
-- the database's owner, on the infra host:
--
--   cd deploy/infra
--   docker compose exec -T postgres psql -U agent_hq -d agent_hq \
--     -v sentry_password="'$(openssl rand -hex 24)'" < ../sentry/roles.sql
--
-- (or pick the password yourself) and put the same password in AHQ_SENTRY_DB_URL in
-- deploy/sentry/sentry.env. Running it again is safe: it resets the password and grants.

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
GRANT SELECT (id, name) ON agentdef TO ahq_sentry;

-- Its settings: read only (you change them on Reports -> Sentry).
GRANT SELECT ON sentrysetting TO ahq_sentry;

-- Its own records.
GRANT SELECT, INSERT, UPDATE, DELETE ON sentryfinding TO ahq_sentry;
GRANT USAGE, SELECT ON SEQUENCE sentryfinding_id_seq TO ahq_sentry;
GRANT SELECT, INSERT, UPDATE ON sentrystate TO ahq_sentry;
