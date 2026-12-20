"""Tool approvals: decide per tool whether agents may call it, must ask you, or can't.

Rules live on each tool server (Settings → Tool servers → Approvals), keyed by tool name, with
"*" for the server's default:

* **allow**: the call just runs.
* **ask**: the call waits for you. An approval card appears in the conversation and in
  the Requests inbox (and on MQTT). Approve, approve and don't ask again for a while in
  that conversation, or deny with a note. If nobody decides within
  AHQ_APPROVAL_TIMEOUT_MINUTES (default 30), the call isn't made and the agent is told so.
* **block**: the call is refused and the agent is told it isn't allowed.

A server can suggest a mode for each of its tools in the tool's MCP metadata
(`{"agent_hq/approval": "ask"}`); the workbench does this for tools that run code. Your
rules always win. Sub-agents follow the same rules as everyone else.

A tool with no rule and no suggestion is allowed, unless the server's "*" rule is
**ask_changes**: then it's allowed only when the server marks it read-only (or you marked
the whole server so), and asks otherwise. Servers you add start with that rule.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from sqlmodel import func, select

from . import db
from .models import ToolApproval, ToolServer

MODES = ("allow", "ask", "block")
ASK_CHANGES = "ask_changes"  # only for "*": ask unless suggested otherwise or read-only
META_KEY = "agent_hq/approval"
LIKE_KEY = "agent_hq/approval_like"  # the tool whose rule covers this one until it has its own


def timeout_seconds() -> float:
    return float(os.environ.get("AHQ_APPROVAL_TIMEOUT_MINUTES", "30")) * 60


def suggested(meta: dict[str, Any] | None) -> str | None:
    mode = (meta or {}).get(META_KEY)
    return mode if mode in MODES else None


def own_rule(rules: dict[str, str] | None, tool: str, meta: dict[str, Any] | None) -> str | None:
    """Your rule for this tool, or for the one it counts as: a new way to run code on a
    workbench follows what you decided for run_shell, rather than asking all over again."""
    for key in (tool, (meta or {}).get(LIKE_KEY)):
        if key and (rules or {}).get(key) in MODES:
            return rules[key]
    return None


def starting_rules(desktop: bool = False) -> dict[str, str]:
    """The rules of a server added without any. Not for a desktop's: its clicks and typing
    aren't marked read-only, and asking before each one would make it unusable."""
    return {} if desktop else {"*": ASK_CHANGES}


def mode_for(rules: dict[str, str] | None, tool: str, meta: dict[str, Any] | None = None,
             read_only: bool = False) -> str:
    """The mode for one tool: its own rule, else the server's "*" rule, else the server's
    suggestion, else allow (with "*" on ask_changes: allow if it's read-only, else ask)."""
    rules = rules or {}
    if mode := own_rule(rules, tool, meta):
        return mode
    if rules.get("*") in MODES:
        return rules["*"]
    if mode := suggested(meta):
        return mode
    return "ask" if rules.get("*") == ASK_CHANGES and not read_only else "allow"


def key(approval_id: str) -> str:
    return f"ahq:approval:{approval_id}"


def remembered(agent_id: str, thread_id: str, server_id: str, tool: str) -> bool:
    """You approved this tool for this agent and conversation, and asked not to be asked again."""
    now = datetime.now(timezone.utc)
    with db.session() as s:
        rows = s.exec(select(ToolApproval).where(
            ToolApproval.agent_id == agent_id, ToolApproval.thread_id == thread_id,
            ToolApproval.server_id == server_id, ToolApproval.tool == tool,
            ToolApproval.status == "approved", ToolApproval.remember_until.is_not(None))).all()
    return any((r.remember_until if r.remember_until.tzinfo else
                r.remember_until.replace(tzinfo=timezone.utc)) > now for r in rows)


def pending_count() -> int:
    with db.session() as s:
        return s.exec(select(func.count()).select_from(ToolApproval)
                      .where(ToolApproval.status == "pending")).one()


def server(server_id: str) -> ToolServer | None:
    with db.session() as s:
        return s.get(ToolServer, server_id)


def sweep() -> int:
    """Mark approvals nobody decided in time as expired (e.g. after a worker restart)."""
    from datetime import timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds() + 60)
    n = 0
    with db.session() as s:
        for r in s.exec(select(ToolApproval).where(ToolApproval.status == "pending")).all():
            created = r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=timezone.utc)
            if created < cutoff:
                r.status, r.decided_at = "expired", datetime.now(timezone.utc)
                s.add(r)
                n += 1
        s.commit()
    return n
