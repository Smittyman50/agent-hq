"""What the sentry reads: who changed the configuration, and every tool call with its
approval decision (docs/sentry.md).

* **Who is acting.** `actor` is a context variable: the sign-in middleware sets it to you
  (via your browser session or an API token), a worker sets it to the agent running a job,
  and anything else (startup, background loops) is "system".
* **Configuration changes.** A listener on every database session records a ConfigChange
  row whenever a watched table changes (agents, tool servers, providers, skills, events,
  webhooks, channels, the sentry's own settings): who, which row, which fields. No values.
* **Tool calls.** `tool_call()` records each call to a tool server with the approval mode
  that applied, where that mode came from, the tool's hints and what happened (ran,
  blocked, denied...). Arguments are masked (app/redact.py) and cut to 1,000 characters.

Both are append-only from Agent HQ's side and pruned after AHQ_AUDIT_KEEP_DAYS (90).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, event, inspect
from sqlmodel import Session

from .config import settings

log = logging.getLogger("agent_hq.audit")

SYSTEM: dict[str, Any] = {"kind": "system", "id": "", "name": "", "via": "", "job_id": None}
actor: ContextVar[dict[str, Any]] = ContextVar("ahq_actor", default=SYSTEM)

# table name -> (target kind, the field that names a row, fields that change on their own)
WATCHED: dict[str, tuple[str, str, set[str]]] = {
    "agentdef": ("agent", "name", {"updated_at", "avatar_version", "avatar_animated", "context_window",
                                   "request_timeout_s", "expires_at", "retired"}),
    "toolserver": ("tool_server", "name", {"catalog_version"}),
    "modelprovider": ("provider", "name", {"oauth", "model_context_windows"}),
    "skill": ("skill", "name", {"updated_at"}),
    "subscription": ("subscription", "topic_filter", set()),
    "webhookendpoint": ("webhook", "name", {"updated_at"}),
    "notificationchannel": ("notification_channel", "name", {"updated_at"}),
    "sentrysetting": ("sentry", "id", {"updated_at"}),
}
_ALWAYS_IGNORED = {"created_at"}
# SystemSetting rows watched like tables: key -> target kind. The sentry's own run settings
# (app/sentry/deploy.py) are its settings too, so a change not made from your browser is R2.
WATCHED_SETTINGS: dict[str, str] = {"sentry_deploy": "sentry", "system": "settings"}


def set_user(name: str, user_id: str, via: str):
    return actor.set({"kind": "user", "id": user_id, "name": name, "via": via, "job_id": None})


def set_agent(agent_id: str, name: str, job_id: str | None):
    return actor.set({"kind": "agent", "id": agent_id, "name": name, "via": "job", "job_id": job_id})


@contextmanager
def acting_as_system():
    """For bookkeeping inside a job that the agent didn't choose (e.g. a learned setting)."""
    token = actor.set(SYSTEM)
    try:
        yield
    finally:
        actor.reset(token)


# --------------------------------------------------------------------------- config changes


def _changed_fields(obj, ignored: set[str]) -> list[str]:
    state = inspect(obj)
    out = []
    for attr in state.mapper.column_attrs:
        key = attr.key
        if key in ignored or key in _ALWAYS_IGNORED:
            continue
        hist = state.attrs[key].history
        if hist.has_changes():
            before = list(hist.deleted)
            after = list(hist.added)
            if before and after and before == after:
                continue
            out.append(key)
    return sorted(out)


def _meta(table: str, obj) -> dict[str, Any]:
    if table == "agentdef":
        return {"is_subagent": bool(getattr(obj, "is_subagent", False)),
                "parent_agent_id": getattr(obj, "parent_agent_id", None)}
    return {}


def _record_changes(session: Session, flush_context, instances) -> None:
    who = actor.get()
    rows = []
    for action, objs in (("create", session.new), ("update", session.dirty), ("delete", session.deleted)):
        for obj in list(objs):
            table = getattr(obj, "__tablename__", None)
            if table == "systemsetting" and getattr(obj, "key", "") in WATCHED_SETTINGS:
                kind, name_field, ignored = WATCHED_SETTINGS[obj.key], "key", set()
                if action == "update":
                    if not session.is_modified(obj, include_collections=False):
                        continue
                    fields = _changed_settings(obj)
                    if not fields:
                        continue
                else:
                    fields = sorted((obj.value or {}).keys()) if action == "create" else []
                rows.append(_row(who, kind, obj, name_field, action, fields, table))
                continue
            if table not in WATCHED:
                continue
            kind, name_field, ignored = WATCHED[table]
            if action == "update":
                if not session.is_modified(obj, include_collections=False):
                    continue
                fields = _changed_fields(obj, ignored)
                if not fields:
                    continue
            elif action == "create":
                fields = []
            else:
                fields = []
            rows.append(_row(who, kind, obj, name_field, action, fields, table))
    for r in rows:
        session.add(r)


def _row(who: dict[str, Any], kind: str, obj, name_field: str, action: str, fields: list[str], table: str):
    from .models import ConfigChange

    return ConfigChange(
        actor_kind=who["kind"], actor_id=who.get("id") or "", actor_name=who.get("name") or "",
        via=who.get("via") or "", job_id=who.get("job_id"), target_kind=kind,
        target_id=str(getattr(obj, "id", None) or getattr(obj, "key", "") or ""),
        target_name=str(getattr(obj, name_field, "") or "")[:200],
        action=action, fields=fields, meta=_meta(table, obj))


def _changed_settings(obj) -> list[str]:
    """The keys of a SystemSetting's value that changed (values aren't recorded)."""
    hist = inspect(obj).attrs["value"].history
    before = (list(hist.deleted) or [{}])[0] or {}
    after = (list(hist.added) or [obj.value])[0] or {}
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


_installed = False


def install() -> None:
    """Record configuration changes on every session (idempotent)."""
    global _installed
    if _installed:
        return
    event.listen(Session, "before_flush", _record_changes)
    _installed = True


install()


# --------------------------------------------------------------------------- tool calls


def _args_text(args: Any) -> str:
    from . import redact

    try:
        text = json.dumps(redact.value(args), default=str, ensure_ascii=False)
    except Exception:
        text = redact.text(str(args))
    return text if len(text) <= 1000 else text[:1000] + "…"


def record_tool_call(**row: Any) -> None:
    from . import db
    from .models import ToolCallLog

    row["args"] = _args_text(row.get("args"))
    try:
        with db.session() as s:
            s.add(ToolCallLog(**row))
            s.commit()
    except Exception as e:  # never let bookkeeping break a run
        log.warning("could not record a tool call: %s", e)


async def tool_call(**row: Any) -> None:
    """Record one tool call (or attempt) without holding up the event loop."""
    if os.environ.get("AHQ_AUDIT_TOOL_CALLS", "1").lower() in ("0", "false", "no"):
        return
    await asyncio.to_thread(record_tool_call, **row)


def mode_source(rules: dict[str, str] | None, tool: str, meta: dict[str, Any] | None) -> str:
    """Where a tool's approval mode came from: rule, server ("*"), suggested or default."""
    from . import approvals

    rules = rules or {}
    if approvals.own_rule(rules, tool, meta):
        return "rule"
    if rules.get("*") in approvals.MODES:
        return "server"
    if approvals.suggested(meta):
        return "suggested"
    return "server" if rules.get("*") == approvals.ASK_CHANGES else "default"


# --------------------------------------------------------------------------- upkeep


def keep_days() -> int:
    return settings.audit_keep_days


def prune() -> None:
    from . import db
    from .models import ConfigChange, ToolCallLog

    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days())
    with db.session() as s:
        s.exec(delete(ToolCallLog).where(ToolCallLog.at < cutoff))
        s.exec(delete(ConfigChange).where(ConfigChange.at < cutoff))
        s.commit()
