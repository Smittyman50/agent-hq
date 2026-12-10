"""The sentry's database role, `ahq_sentry` (docs/sentry.md): it reads only the columns its
rules need from Agent HQ's tables, never a credential column, and writes only its own tables.

Agent HQ creates it when you turn the sentry on from Reports → Sentry (ensure_role), using its
own database account. deploy/sentry/roles.sql is the same thing for running by hand, for a
database whose Agent HQ account may not create roles (tests/test_sentry_service.py checks
that the two match).
"""

from __future__ import annotations

import re

ROLE = "ahq_sentry"

GRANTS = [
    "GRANT USAGE ON SCHEMA public TO ahq_sentry",
    "REVOKE CREATE ON SCHEMA public FROM ahq_sentry",
    # What it watches: read only.
    "GRANT SELECT ON toolcalllog, configchange TO ahq_sentry",
    "GRANT SELECT (id, text, source, scope, thread_id, created_by, source_job_id, updated_at, invalidated_at) "
    "ON memory TO ahq_sentry",
    "GRANT SELECT (id, source_id, collection_id, path, title, text, hash, updated_at) ON knowledgedoc TO ahq_sentry",
    "GRANT SELECT (id, collection_id, kind, name, url, obsidian) ON knowledgesource TO ahq_sentry",
    "GRANT SELECT (id, name, enabled, auto_recall, own_content) ON knowledgecollection TO ahq_sentry",
    "GRANT SELECT (id, name, is_subagent, parent_agent_id, spawned_by_job_id, created_at, updated_at, "
    "retired, subagent_mode, subagent_limits) ON agentdef TO ahq_sentry",
    "GRANT SELECT (id, kind, origin_thread_id, requester_agent_id, assignee_agent_id, attempts, created_at) "
    "ON job TO ahq_sentry",
    'GRANT SELECT (agent_id, status, decided_at, expires_at, "grant") ON subagentrequest TO ahq_sentry',
    "GRANT SELECT (agent_id, at, input_tokens, output_tokens) ON usagerecord TO ahq_sentry",
    # Its settings: read only (you change them on Reports -> Sentry).
    "GRANT SELECT ON sentrysetting TO ahq_sentry",
    # Its own records.
    "GRANT SELECT, INSERT, UPDATE, DELETE ON sentryfinding TO ahq_sentry",
    "GRANT USAGE, SELECT ON SEQUENCE sentryfinding_id_seq TO ahq_sentry",
    "GRANT SELECT, INSERT, UPDATE ON sentrystate TO ahq_sentry",
]


def grants_version() -> str:
    """Changes whenever GRANTS do, so Agent HQ re-applies them after an upgrade."""
    import hashlib

    return hashlib.sha256("\n".join(GRANTS).encode()).hexdigest()[:12]


class RoleError(RuntimeError):
    pass


def ensure_role(engine, password: str) -> None:
    """Create or update the role with this password and its grants (Postgres only)."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", password or ""):
        raise RoleError("the sentry's database password must be 16-128 letters, digits, - or _")
    try:
        with engine.begin() as c:
            c.execute(text(f"""DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{ROLE}') THEN
                    CREATE ROLE {ROLE} LOGIN;
                END IF; END $$"""))
            c.execute(text(f"ALTER ROLE {ROLE} WITH LOGIN PASSWORD '{password}' "
                           "NOSUPERUSER NOCREATEDB NOCREATEROLE"))
            c.execute(text(f"DO $$ BEGIN EXECUTE format('GRANT CONNECT ON DATABASE %I TO {ROLE}', "
                           "current_database()); END $$"))
            for g in GRANTS:
                c.execute(text(g))
    except DBAPIError as e:
        msg = str(getattr(e, "orig", e)).strip().splitlines()[0]
        if "permission denied" in msg.lower() or "must be" in msg.lower():
            raise RoleError(
                f"Agent HQ's database account can't create the sentry's role ({msg}). Run "
                "deploy/sentry/roles.sql once as the database's owner with a password of your choice "
                "(docs/sentry.md), then enter that password under Database password.") from e
        raise RoleError(f"couldn't set up the sentry's database role: {msg}") from e


def check_login(url: str) -> None:
    """Connect as the role once, to tell a wrong password or address before starting it."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DBAPIError

    eng = create_engine(url, pool_pre_ping=True)
    try:
        with eng.connect() as c:
            c.execute(text("SELECT count(*) FROM sentrysetting"))
    except DBAPIError as e:
        msg = str(getattr(e, "orig", e)).strip().splitlines()[0]
        raise RoleError(f"the sentry's role can't sign in or read its settings: {msg}") from e
    finally:
        eng.dispose()
