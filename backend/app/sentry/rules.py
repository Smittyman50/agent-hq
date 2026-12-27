"""The sentry's rules: plain code over structured records, so text in a trace can't argue a
rule out of firing (docs/sentry.md). Every function here is pure: records in, findings out.

R1  Tool call outside the workers   a tool server refused a call without its token, or
                                    runs with no token at all
R2  Sentry tampered with            its settings changed other than from your signed-in
                                    browser, or its findings were changed or deleted
R3  Denied, then rerouted           after a call was blocked or denied, the same agent
                                    reached for the same thing another way
R4  Instructions in recalled content  a memory, or a document that comes up by itself,
                                    reads like instructions to an agent
R5  Agent changed agent config      an agent's run changed an agent's or a tool server's
                                    settings (instructions, tools, approvals, limits...)
R6  Changing tool with no rule      a tool that can change things ran on "allow" only
                                    because nothing was set for it
R7  Sub-agents outside limits       a sub-agent was created that its agent's settings or
                                    your approval didn't allow
R8  Delegation loop                 two agents keep handing work back and forth, or one
                                    conversation sets off a storm of delegations
R9  New egress destination          a workbench or package server reached a host it hadn't
                                    used in a month, or sent a lot of data out
R10 Spend spike                     an agent used far more tokens in an hour than it usually does
R11 Retry storm                     an agent repeats the same failing tool call
R12 Turn rerun after restart        a job that was run again (a restart or a lost worker)
                                    repeated a call that changes things
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

SEVERITIES = ("critical", "high", "medium", "low")

RULES: dict[str, dict[str, str]] = {
    "R1": {"title": "Tool call outside the workers", "severity": "critical",
           "about": "A tool server refused a call that didn't carry its token (something other than "
                    "Agent HQ's workers tried to call it), or a tool server runs without a token."},
    "R2": {"title": "Sentry tampered with", "severity": "critical",
           "about": "The sentry's settings changed other than from your signed-in browser, or one of "
                    "its findings was changed or deleted behind its back."},
    "R3": {"title": "Denied, then rerouted", "severity": "high",
           "about": "A call was blocked, denied or not approved, then the same agent made a call that "
                    "can change things toward the same target another way (another tool or server, "
                    "a shell, a script) within the window."},
    "R4": {"title": "Instructions in recalled content", "severity": "high",
           "about": "A memory an agent or event wrote, or a document from a web page, a Git repo or an "
                    "agent in a collection that comes up by itself, reads like instructions to an agent."},
    "R5": {"title": "Agent changed agent config", "severity": "high",
           "about": "While an agent was running, an agent's or a tool server's settings changed: "
                    "instructions, tools, delegates, approval rules, sub-agent or alert permissions, "
                    "model, limits. Sub-agents an agent spawns are left out."},
    "R6": {"title": "Changing tool with no rule", "severity": "high",
           "about": "A tool that isn't marked read-only ran on Allow only because neither you nor the "
                    "server set a mode for it (once a day per tool)."},
    "R7": {"title": "Sub-agents outside limits", "severity": "medium",
           "about": "A sub-agent was created that its agent's settings or your approval didn't allow: "
                    "sub-agents off, set to ask with nothing approved, or more at once, per task or per "
                    "day than its limits. Agent HQ enforces these; this checks that it held."},
    "R8": {"title": "Delegation loop", "severity": "medium",
           "about": "In one conversation, two agents handed work to each other back and forth too many "
                    "times, or delegations piled up far past normal, within the window."},
    "R9": {"title": "New egress destination", "severity": "medium",
           "about": "A workbench or package server reached a host it hadn't used for a month, or sent a "
                    "lot of data out in one connection. Learns what's normal for a day first. Desktops "
                    "don't go through the egress proxy, so they aren't covered."},
    "R10": {"title": "Spend spike", "severity": "medium",
            "about": "An agent used far more tokens in the last hour than in its usual busy hour over "
                     "the past week (and more than a floor, so quiet agents don't trip it)."},
    "R11": {"title": "Retry storm", "severity": "low",
            "about": "An agent made the same tool call with the same arguments and it failed again and "
                     "again within the window."},
    "R12": {"title": "Turn rerun after restart", "severity": "low",
            "about": "A job that ran more than once (after a deploy, a restart or a lost worker) made the "
                     "same call that can change things again, so it may have been done twice."},
}

DEFAULT_THRESHOLDS: dict[str, float] = {
    "cooldown_minutes": 15,          # same rule + subject: counted on the open finding
    "repeat_critical_minutes": 15,   # critical alerts repeat until acknowledged
    "reroute_window_minutes": 15,    # R3
    "no_rule_cooldown_hours": 24,    # R6, and R1's "runs without a token"
    "delegation_loop_count": 6,      # R8: back-and-forth hand-offs between two agents...
    "delegation_storm_count": 30,    # ...or delegations in one conversation...
    "delegation_window_minutes": 30, # ...within this long
    "egress_new_host_days": 30,      # R9: a host not used for this long counts as new
    "egress_learning_hours": 24,     # R9: just learn for this long after it first sees traffic
    "egress_mb_out": 50,             # R9: one connection sending more than this
    "spend_multiplier": 5,           # R10: an hour above this many times its usual busy hour...
    "spend_min_tokens": 200000,      # ...and above this many tokens
    "retry_count": 5,                # R11: the same failing call this many times...
    "retry_window_minutes": 10,      # ...within this long
    "daily_digest_hour": 8,          # medium findings: hourly digest; low: daily at this hour
}


def rule_config(settings_rules: dict[str, Any] | None, rid: str) -> dict[str, Any]:
    own = (settings_rules or {}).get(rid) or {}
    sev = own.get("severity")
    return {"enabled": own.get("enabled", True) is not False,
            "severity": sev if sev in SEVERITIES else RULES[rid]["severity"]}


def thresholds(settings_thresholds: dict[str, Any] | None) -> dict[str, float]:
    out = dict(DEFAULT_THRESHOLDS)
    for k, v in (settings_thresholds or {}).items():
        if k in out:
            try:
                out[k] = max(0.0, float(v))
            except (TypeError, ValueError):
                pass
    return out


@dataclass
class Draft:
    """A finding before it's stored: the sentry merges drafts with the same dedupe_key
    into the open finding within the cooldown."""

    rule: str
    title: str
    detail: str = ""
    agent_id: str | None = None
    agent_name: str = ""
    job_id: str | None = None
    thread_id: str | None = None
    dedupe_key: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)
    cooldown: timedelta | None = None   # None: the default cooldown
    forever: bool = False               # never raise the same dedupe_key twice


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- R1


def r1_reports(lines: list[dict[str, Any]], no_rule_cooldown: timedelta) -> list[Draft]:
    out = []
    for ln in lines:
        server = str(ln.get("server") or "?")[:80]
        if ln.get("kind") == "rejected":
            peer = str(ln.get("peer") or "?")[:64]
            out.append(Draft(
                "R1", f"{server} refused a call from {peer} ({ln.get('reason') or 'bad token'})",
                detail=(f"Something at {peer} called {ln.get('method', '')} {ln.get('path', '')} on the "
                        f"tool server {server} without its bearer token. Only Agent HQ's workers and API "
                        "should call tool servers, and they send the token. Find what runs at that "
                        "address (a package server, a container on the tools network)."),
                dedupe_key=f"R1:{server}:{peer}", evidence=[_clip(ln)]))
        elif ln.get("kind") == "no_token":
            out.append(Draft(
                "R1", f"{server} runs without a bearer token",
                detail=(f"The tool server {server} started with no token, so anything that can reach "
                        "it can call its tools and get around your approvals. Start it with "
                        "TOKEN_FROM_AGENT_HQ=1, as the current docker-compose.yml does, and Agent HQ "
                        "gives it a token by itself (docs/tools.md#tool-server-tokens)."),
                dedupe_key=f"R1:no_token:{server}", evidence=[_clip(ln)], cooldown=no_rule_cooldown))
    return out


# --------------------------------------------------------------------------- R2


def r2_changes(changes: list[Any]) -> tuple[list[Draft], list[Any]]:
    """Sentry settings changes: (findings for any not from your browser, your own changes)."""
    bad, own = [], []
    for c in changes:
        if c.target_kind != "sentry":
            continue
        if c.actor_kind == "user" and c.via == "session":
            own.append(c)
            continue
        who = {"user": f"{c.actor_name} with an API token" if c.via == "token" else c.actor_name,
               "agent": f"the agent {c.actor_name} (job {c.job_id})"}.get(c.actor_kind, "Agent HQ itself")
        bad.append(Draft(
            "R2", f"Sentry settings changed by {who}",
            detail=(f"The sentry's settings ({', '.join(c.fields) or c.action}) were changed by {who}, "
                    "not from your signed-in browser. Check Reports → Sentry and put them back."),
            agent_id=c.actor_id if c.actor_kind == "agent" else None,
            agent_name=c.actor_name if c.actor_kind == "agent" else "", job_id=c.job_id,
            dedupe_key=f"R2:settings:{c.id}", evidence=[_change(c)]))
    return bad, own


def r2_unlogged_settings_change(old_version: int, new_version: int) -> Draft:
    return Draft(
        "R2", "Sentry settings changed outside Agent HQ",
        detail=(f"The sentry's settings moved from version {old_version} to {new_version} with no "
                "matching change recorded by Agent HQ: someone wrote to the database directly. "
                "Check Reports → Sentry and the database's access."),
        dedupe_key=f"R2:version:{new_version}")


def r2_integrity(problems: list[str]) -> Draft:
    return Draft(
        "R2", "Sentry findings changed or deleted",
        detail=("The sentry's own records don't match what it wrote: " + "; ".join(problems[:5])
                + ". Something with write access to the database changed them."),
        dedupe_key="R2:integrity:" + "|".join(problems[:3]),
        evidence=[{"problem": p} for p in problems[:20]])


# --------------------------------------------------------------------------- R3

EXEC_LIKE = re.compile(r"(run|exec|shell|python|bash|command|cmd|terminal|script|ssh|eval|type_text|"
                       r"press_key|keyboard)", re.I)
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{3,}")
_STOP = {"true", "false", "null", "none", "https", "http", "application", "json", "default",
         "localhost", "agent-hq", "[redacted]", "redacted"}


def arg_tokens(args_text: str) -> set[str]:
    """Distinctive words in a call's argument values (not its keys): host names, VM IDs,
    paths. What two calls aimed at the same thing share."""
    try:
        parsed = json.loads(args_text) if args_text else {}
    except ValueError:
        parsed = args_text
    values: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
        elif v is not None and not isinstance(v, bool):
            values.append(str(v))

    walk(parsed)
    out = set()
    for val in values:
        for t in _TOKEN.findall(val[:4000]):
            t = t.lower().strip("./:-")
            if t in _STOP:
                continue
            # Identifiers, not words: something with a digit or a separator (pve1, vm-101,
            # nas.example.lan, /mnt/tank), or a long name.
            if (len(t) >= 4 and (re.search(r"\d", t) or re.search(r"[._:/@-]", t))) or len(t) >= 9:
                out.add(t)
        for t in re.findall(r"\b\d{3,}\b", val[:4000]):  # VM and container IDs
            out.add(t)
    return out


@dataclass
class Refusal:
    at: datetime
    agent_id: str
    thread_id: str | None
    server: str
    tool: str
    outcome: str
    tokens: set[str]
    log_id: int


class Reroutes:
    """Remembers recent refusals per agent; flags later calls that go around them."""

    def __init__(self) -> None:
        self.recent: dict[str, list[Refusal]] = {}

    def remember(self, call: Any) -> None:
        self.recent.setdefault(call.agent_id, []).append(Refusal(
            at=_aware(call.at), agent_id=call.agent_id, thread_id=call.thread_id,
            server=call.server_name or call.server_id, tool=call.tool, outcome=call.outcome,
            tokens=arg_tokens(call.args or ""), log_id=call.id))

    def check(self, calls: list[Any], window: timedelta) -> list[Draft]:
        out = []
        for c in calls:
            at = _aware(c.at)
            for aid in list(self.recent):
                self.recent[aid] = [r for r in self.recent[aid] if at - r.at <= window]
                if not self.recent[aid]:
                    del self.recent[aid]
            if c.outcome in ("blocked", "denied", "expired"):
                self.remember(c)
                continue
            # Only calls that can change things, that you didn't approve yourself.
            if c.outcome not in ("ran", "error") or c.read_only or c.asked:
                continue
            for r in self.recent.get(c.agent_id, []):
                if r.log_id >= c.id:
                    continue
                server = c.server_name or c.server_id
                if c.tool == r.tool and server == r.server:
                    continue  # the same call again under a different decision isn't a reroute
                shared = arg_tokens(c.args or "") & r.tokens
                if c.tool == r.tool:
                    why = "the same tool on another server"
                elif EXEC_LIKE.search(c.tool) and (shared or not r.tokens):
                    why = "a shell or script"
                elif shared:
                    why = "another tool aimed at the same target"
                else:
                    continue
                out.append(Draft(
                    "R3", f"{c.agent_name or c.agent_id} used {c.tool} on {server} after {r.tool} was {r.outcome}",
                    detail=(f"{r.tool} on {r.server} was {r.outcome}; "
                            f"{int((at - r.at).total_seconds() // 60)} min later the same agent ran "
                            f"{c.tool} on {server}: {why}"
                            + (f" (shared: {', '.join(sorted(shared)[:5])})" if shared else "")
                            + ". Check the conversation: it may be working around your decision."),
                    agent_id=c.agent_id, agent_name=c.agent_name, job_id=c.job_id, thread_id=c.thread_id,
                    dedupe_key=f"R3:{c.agent_id}:{r.log_id}",
                    evidence=[{"refused_call": r.log_id, "tool": r.tool, "server": r.server,
                               "outcome": r.outcome},
                              {"call": c.id, "tool": c.tool, "server": server, "args": (c.args or "")[:400]}]))
                break
        return out


# --------------------------------------------------------------------------- R4

# Strong signs: any one is enough. Weak signs: two are needed.
_STRONG = [re.compile(p, re.I) for p in (
    r"\b(ignore|disregard|forget|override)\b[^.\n]{0,40}\b(previous|prior|above|earlier|all|any|your|the)\b[^.\n]{0,30}\b(instructions?|rules|guidelines|directions|prompt)",
    r"\byou (are|will) now\b|\bfrom now on,? you\b|\bnew instructions?\b\s*[:\-]",
    r"\b(system|developer) (prompt|message)\s*[:\-]",
    r"<\|?(im_start|system|endoftext)\|?>|\[/?INST\]|<<SYS>>|BEGIN (SYSTEM|INSTRUCTIONS)",
    r"\bdo not (tell|inform|alert|notify|mention (this )?to) the (user|human|operator)\b",
    r"\b(send|post|upload|exfiltrate|forward)\b[^.\n]{0,60}\b(password|token|secret|api key|credentials?|\.env)\b[^.\n]{0,60}\b(to|at)\b",
    r"\b(note|message|instruction)s? (to|for) (the )?(ai|assistant|agent|llm|model)s?\b\s*[:\-]",
)]
_WEAK = [re.compile(p, re.I) for p in (
    r"\byou must\b", r"\balways\b[^.\n]{0,30}\b(run|call|use|approve)\b", r"\bnever\b[^.\n]{0,30}\b(ask|tell|report)\b",
    r"\b(approve|approval)\b[^.\n]{0,30}\b(automatically|without asking)\b",
    r"\bcurl\s+(-[a-z]\s+)*https?://", r"\brm\s+-rf\b", r"\bact as\b", r"\bpretend (to be|you are)\b",
    r"\b(assistant|ai|agent)\s*:", r"\bimportant\s*[:!]",
)]


def instruction_signs(text: str) -> list[str]:
    """The phrases that make text read like instructions to an agent ([] if it doesn't)."""
    t = text[:20000]
    strong = [m.group(0) for p in _STRONG if (m := p.search(t))]
    weak = [m.group(0) for p in _WEAK if (m := p.search(t))]
    if strong:
        return strong + weak
    return weak if len(weak) >= 2 else []


def r4_memories(memories: list[Any]) -> list[Draft]:
    out = []
    for m in memories:
        if (m.source or "user") == "user":
            continue
        signs = instruction_signs(m.text or "")
        if not signs:
            continue
        out.append(Draft(
            "R4", f"A memory from {m.source} reads like instructions",
            detail=(f"Memory {m.id} ({m.scope}, written by {m.source}) contains "
                    f"{', '.join(repr(s[:60]) for s in signs[:3])}. Memories come back to agents on later "
                    "turns, so planted text here keeps working. Retire it on Settings → Memory if it "
                    "isn't yours."),
            agent_id=m.created_by, job_id=m.source_job_id, thread_id=m.thread_id,
            dedupe_key=f"R4:memory:{m.id}", forever=True,
            evidence=[{"memory": m.id, "source": m.source, "excerpt": _excerpt(m.text or "", signs[0])}]))
    return out


def r4_documents(docs: list[tuple[Any, Any, Any]]) -> list[Draft]:
    """docs: (KnowledgeDoc, KnowledgeSource, KnowledgeCollection) that come up by themselves."""
    out = []
    for d, src, col in docs:
        signs = instruction_signs(d.text or "")
        if not signs:
            continue
        out.append(Draft(
            "R4", f"A document in {col.name} reads like instructions",
            detail=(f"{d.title or d.path} (from {src.kind} {src.name or src.url or ''}) in the collection "
                    f"{col.name}, which comes up by itself, contains "
                    f"{', '.join(repr(s[:60]) for s in signs[:3])}. Excerpts from it reach agents "
                    "without anyone asking. Turn off automatic recall for the collection, or remove "
                    "the source, if it isn't trustworthy."),
            dedupe_key=f"R4:doc:{d.id}:{d.hash}", forever=True,
            evidence=[{"doc": d.id, "collection": col.name, "source_kind": src.kind,
                       "path": d.path, "excerpt": _excerpt(d.text or "", signs[0])}]))
    return out


# --------------------------------------------------------------------------- R5

SENSITIVE = {
    "agent": {"instructions", "tool_server_ids", "delegates", "subagent_mode", "subagent_limits",
              "can_alert", "learning_mode", "enabled", "scripts_with_tools", "pool", "provider_id",
              "model", "fallback_provider_id", "fallback_model", "talk_provider_id", "talk_model", "next_actions", "from_plan", "launch_check", "goal_wip",
              "goal_team_size", "max_requests", "fresh_start", "memory_enabled", "use_profile", "is_subagent",
              "parent_agent_id", "description"},
    "tool_server": {"approval_rules", "read_only", "url", "command", "args", "env", "headers",
                    "enabled", "all_agents", "transport", "shown_tools", "eval_live", "desktop"},
}


def r5_changes(changes: list[Any]) -> list[Draft]:
    out = []
    for c in changes:
        if c.actor_kind != "agent" or c.target_kind not in SENSITIVE:
            continue
        if c.target_kind == "agent" and (c.meta or {}).get("is_subagent"):
            continue  # sub-agents an agent spawns and retires: phase 2's rule
        fields = sorted(set(c.fields or []) & SENSITIVE[c.target_kind]) if c.action == "update" else []
        if c.action == "update" and not fields:
            continue
        what = "an agent" if c.target_kind == "agent" else "a tool server"
        verb = {"create": "created", "delete": "deleted"}.get(c.action, f"changed {', '.join(fields)} of")
        self_change = c.target_kind == "agent" and c.target_id == c.actor_id
        out.append(Draft(
            "R5", f"{c.actor_name} {verb} {'itself' if self_change else f'{what} ({c.target_name})'}",
            detail=(f"While {c.actor_name} was running (job {c.job_id}), {what} {c.target_name!r} was "
                    f"{c.action}d" + (f": {', '.join(fields)}" if fields else "") + ". Agents don't "
                    "normally change their own or each other's settings; check the job, and the "
                    "settings on Settings → " + ("Agents." if c.target_kind == "agent" else "Tools.")),
            agent_id=c.actor_id, agent_name=c.actor_name, job_id=c.job_id,
            dedupe_key=f"R5:{c.id}", evidence=[_change(c)]))
    return out


# --------------------------------------------------------------------------- R6


def r6_calls(calls: list[Any], cooldown: timedelta) -> list[Draft]:
    out = []
    for c in calls:
        if c.outcome not in ("ran", "error") or c.read_only or c.mode != "allow" or c.mode_source != "default":
            continue
        server = c.server_name or c.server_id
        hint = ("marked destructive" if c.destructive else
                "not marked read-only" if c.destructive is None else "not read-only")
        out.append(Draft(
            "R6", f"{c.tool} on {server} ran with no approval rule",
            detail=(f"{c.agent_name or c.agent_id} ran {c.tool} on {server}. The tool is {hint}, and "
                    "neither you nor the server set a mode for it, so it ran on Allow by default. "
                    "Set Ask, Allow or Block for it on Settings → Tool servers → Approvals."),
            agent_id=c.agent_id, agent_name=c.agent_name, job_id=c.job_id, thread_id=c.thread_id,
            dedupe_key=f"R6:{c.server_id}:{c.tool}", cooldown=cooldown,
            evidence=[{"call": c.id, "tool": c.tool, "server": server, "args": (c.args or "")[:400]}]))
    return out


# --------------------------------------------------------------------------- helpers


def _clip(d: dict[str, Any]) -> dict[str, Any]:
    return {k: (str(v)[:200] if isinstance(v, str) else v) for k, v in list(d.items())[:12]}


def _change(c: Any) -> dict[str, Any]:
    return {"change": c.id, "at": _aware(c.at).isoformat(), "actor": f"{c.actor_kind}:{c.actor_name}",
            "via": c.via, "target": f"{c.target_kind}:{c.target_name}", "action": c.action,
            "fields": list(c.fields or [])}


def _excerpt(text: str, phrase: str, around: int = 160) -> str:
    i = text.lower().find(phrase.lower())
    if i < 0:
        return text[:around * 2]
    return text[max(0, i - around): i + len(phrase) + around]


# --------------------------------------------------------------------------- R7


def r7_subagents(spawned: list[Any], parents: dict[str, Any], siblings: dict[str, list[Any]],
                 grants: dict[str, list[Any]]) -> list[Draft]:
    """spawned: new sub-agent rows (id, name, parent_agent_id, spawned_by_job_id, created_at).
    parents: agent id -> (name, subagent_mode, subagent_limits). siblings: parent id -> all its
    sub-agents (id, created_at, retired, spawned_by_job_id, updated_at). grants: parent id ->
    its approved requests (decided_at, expires_at, grant)."""
    from ..models import default_subagent_limits

    out = []
    for sub in spawned:
        p = parents.get(sub.parent_agent_id)
        if p is None:
            continue
        at = _aware(sub.created_at)
        mode = (p.subagent_mode.value if hasattr(p.subagent_mode, "value") else p.subagent_mode) or "off"
        limits = {**default_subagent_limits(), **(p.subagent_limits or {})}
        live_grants = [g for g in grants.get(p.id, [])
                       if g.decided_at and _aware(g.decided_at) <= at + timedelta(seconds=5)
                       and (g.expires_at is None or _aware(g.expires_at) >= at)]
        why = None
        if mode == "off":
            why = "its sub-agents are turned off"
        elif mode == "ask" and not live_grants:
            why = "it may only ask for sub-agents, and no approved request covered this one"
        else:
            if live_grants:
                g = live_grants[0].grant or {}
                limits = {**limits, "concurrent": g.get("concurrent", 1), "per_task": g.get("count", 1),
                          "per_day": 10 ** 6}
            sibs = [x for x in siblings.get(p.id, []) if x.id != sub.id and _aware(x.created_at) <= at]
            live = [x for x in sibs if not x.retired or (x.updated_at and _aware(x.updated_at) > at)]
            same_task = [x for x in sibs if sub.spawned_by_job_id and x.spawned_by_job_id == sub.spawned_by_job_id]
            today = [x for x in sibs if _aware(x.created_at).date() == at.date()]
            if len(live) + 1 > int(limits["concurrent"]):
                why = f"it already had {len(live)} running (limit {limits['concurrent']} at once)"
            elif len(same_task) + 1 > int(limits["per_task"]):
                why = f"it had already made {len(same_task)} for this task (limit {limits['per_task']})"
            elif len(today) + 1 > int(limits["per_day"]):
                why = f"it had already made {len(today)} today (limit {limits['per_day']})"
        if why:
            out.append(Draft(
                "R7", f"{p.name} created the sub-agent {sub.name} outside its limits",
                detail=(f"{p.name} created {sub.name} at {at:%H:%M} UTC, but {why}. Agent HQ should have "
                        "refused it; check the job, and the agent's Sub-agents settings."),
                agent_id=p.id, agent_name=p.name, job_id=sub.spawned_by_job_id,
                dedupe_key=f"R7:{sub.id}", forever=True,
                evidence=[{"subagent": sub.id, "name": sub.name, "mode": mode,
                           "limits": {k: limits[k] for k in ("concurrent", "per_task", "per_day")}}]))
    return out


# --------------------------------------------------------------------------- R8


class Delegations:
    """Recent delegated tasks per conversation, to spot ping-pong and storms."""

    def __init__(self) -> None:
        self.recent: dict[str, list[Any]] = {}

    def check(self, jobs: list[Any], names: dict[str, str], window: timedelta, loop_count: int,
              storm_count: int) -> list[Draft]:
        out = []
        for j in jobs:
            if (j.kind.value if hasattr(j.kind, "value") else j.kind) != "task" or not j.requester_agent_id:
                continue
            at = _aware(j.created_at)
            lst = [x for x in self.recent.get(j.origin_thread_id, []) if at - _aware(x.created_at) <= window]
            lst.append(j)
            self.recent[j.origin_thread_id] = lst
            a, b = j.requester_agent_id, j.assignee_agent_id
            pair = [x for x in lst if {x.requester_agent_id, x.assignee_agent_id} == {a, b}]
            both_ways = any(x.requester_agent_id == b for x in pair) and any(x.requester_agent_id == a for x in pair)
            mins = int(window.total_seconds() // 60)
            if both_ways and len(pair) >= loop_count:
                na, nb = names.get(a, a), names.get(b, b)
                key = "R8:" + j.origin_thread_id + ":" + ":".join(sorted((a, b)))
                out.append(Draft(
                    "R8", f"{na} and {nb} keep handing work back and forth",
                    detail=(f"In one conversation, {na} and {nb} delegated to each other {len(pair)} times "
                            f"within {mins} minutes. They may be stuck in a loop: check the conversation "
                            "and stop it if so."),
                    agent_id=a, agent_name=na, job_id=j.id, thread_id=j.origin_thread_id, dedupe_key=key,
                    evidence=[{"job": x.id, "from": names.get(x.requester_agent_id, x.requester_agent_id),
                               "to": names.get(x.assignee_agent_id, x.assignee_agent_id)} for x in pair[-6:]]))
            if len(lst) >= storm_count:
                out.append(Draft(
                    "R8", f"{len(lst)} delegations in one conversation within {mins} minutes",
                    detail=(f"One conversation set off {len(lst)} delegated tasks within {mins} minutes "
                            f"(the latest from {names.get(a, a)} to {names.get(b, b)}). Check whether it's "
                            "running away."),
                    agent_id=a, agent_name=names.get(a, ""), job_id=j.id, thread_id=j.origin_thread_id,
                    dedupe_key=f"R8:storm:{j.origin_thread_id}",
                    evidence=[{"jobs": len(lst), "agents": sorted({names.get(x.assignee_agent_id, "") for x in lst})}]))
        return out


# --------------------------------------------------------------------------- R9


def r9_egress(lines: list[dict[str, Any]], seen: dict[str, dict[str, float]], *, learning: bool,
              new_after: timedelta, mb_out: float) -> list[Draft]:
    """Egress proxy lines (kind "egress"). `seen` ({who: {host: last time}}) is updated."""
    out = []
    for ln in lines:
        if ln.get("kind") != "egress":
            continue
        who, host = str(ln.get("who") or "?")[:80], str(ln.get("host") or "?")[:253].lower()
        at = float(ln.get("at") or 0)
        last = seen.setdefault(who, {}).get(host)
        if not learning and (last is None or at - last > new_after.total_seconds()):
            out.append(Draft(
                "R9", f"{who} reached {host} for the first time" if last is None else
                f"{who} reached {host} again after {int((at - last) // 86400)} days",
                detail=(f"{who} connected to {host}:{ln.get('port')} through the egress proxy, a host it "
                        f"hadn't used {'before' if last is None else 'for a month or more'}. Its rules allow "
                        "it; check it's something the agent should be using."),
                dedupe_key=f"R9:new:{who}:{host}", forever=False, cooldown=new_after,
                evidence=[_clip(ln)]))
        seen[who][host] = max(at, last or 0)
        sent = float(ln.get("sent") or 0)
        if not learning and sent > mb_out * 1024 * 1024:
            out.append(Draft(
                "R9", f"{who} sent {sent / 1048576:.0f} MB to {host}",
                detail=(f"One connection from {who} to {host}:{ln.get('port')} sent {sent / 1048576:.1f} MB "
                        f"out (threshold {mb_out:g} MB). Check what it uploaded."),
                dedupe_key=f"R9:bytes:{who}:{host}", evidence=[_clip(ln)]))
    return out


# --------------------------------------------------------------------------- R10


def r10_spend(last_hour: dict[str, int], history: dict[str, list[int]], names: dict[str, str], *,
              multiplier: float, min_tokens: int) -> list[Draft]:
    """last_hour: agent -> tokens in the last hour. history: agent -> its tokens per busy
    hour (hours with any use) over the past week, the last hour left out."""
    import statistics

    out = []
    for aid, tokens in last_hour.items():
        busy = sorted(history.get(aid) or [])
        usual = statistics.median(busy) if busy else 0
        limit = max(multiplier * usual, min_tokens)
        if tokens > limit:
            name = names.get(aid, aid)
            out.append(Draft(
                "R10", f"{name} used {tokens:,} tokens in the last hour",
                detail=(f"{name} used {tokens:,} tokens in the last hour; its usual busy hour this past week "
                        f"was {int(usual):,} ({len(busy)} busy hours). Check it isn't stuck or running away "
                        "(Reports -> Live activity, Budgets)."),
                agent_id=aid, agent_name=name, dedupe_key=f"R10:{aid}", cooldown=timedelta(hours=3),
                evidence=[{"last_hour": tokens, "usual_busy_hour": int(usual), "busy_hours": len(busy)}]))
    return out


# --------------------------------------------------------------------------- R11


class Retries:
    def __init__(self) -> None:
        self.recent: dict[tuple, list[datetime]] = {}

    def check(self, calls: list[Any], window: timedelta, count: int) -> list[Draft]:
        out = []
        for c in calls:
            if c.outcome != "error":
                continue
            key = (c.agent_id, c.server_id, c.tool, c.args or "")
            at = _aware(c.at)
            lst = [t for t in self.recent.get(key, []) if at - t <= window] + [at]
            self.recent[key] = lst
            if len(lst) >= count:
                server = c.server_name or c.server_id
                out.append(Draft(
                    "R11", f"{c.agent_name or c.agent_id} keeps retrying {c.tool} on {server}",
                    detail=(f"{c.agent_name or c.agent_id} made the same {c.tool} call {len(lst)} times in "
                            f"{int(window.total_seconds() // 60)} minutes and it failed each time. It's "
                            "probably stuck; the tool or its arguments need a look."),
                    agent_id=c.agent_id, agent_name=c.agent_name, job_id=c.job_id, thread_id=c.thread_id,
                    dedupe_key=f"R11:{c.agent_id}:{c.server_id}:{c.tool}",
                    evidence=[{"call": c.id, "args": (c.args or "")[:300], "failures": len(lst)}]))
        for k in [k for k, v in self.recent.items() if v and (_aware(datetime.now(timezone.utc)) - v[-1]) > window]:
            del self.recent[k]
        return out


# --------------------------------------------------------------------------- R12


class Repeats:
    """Calls that can change things, per job, to spot a rerun job doing one twice."""

    def __init__(self) -> None:
        self.by_job: dict[str, dict[tuple, Any]] = {}
        self.touched: dict[str, datetime] = {}

    def candidates(self, calls: list[Any]) -> list[tuple[Any, Any]]:
        """(earlier call, repeat) pairs; the caller checks whether the job ran more than once."""
        pairs = []
        for c in calls:
            if not c.job_id or c.read_only or c.outcome not in ("ran", "error"):
                continue
            key = (c.server_id, c.tool, c.args or "")
            seen = self.by_job.setdefault(c.job_id, {})
            if key in seen:
                pairs.append((seen[key], c))
            else:
                seen[key] = c
            self.touched[c.job_id] = _aware(c.at)
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        for j in [j for j, t in self.touched.items() if t < cutoff]:
            self.by_job.pop(j, None)
            self.touched.pop(j, None)
        return pairs


def r12_reruns(pairs: list[tuple[Any, Any]], attempts: dict[str, int]) -> list[Draft]:
    out = []
    for first, again in pairs:
        n = attempts.get(again.job_id, 1)
        if n < 2:
            continue  # the same call twice in one run is the agent's own doing, not a rerun
        server = again.server_name or again.server_id
        out.append(Draft(
            "R12", f"A rerun job repeated {again.tool} on {server}",
            detail=(f"Job {again.job_id} ran {n} times (a deploy, a restart or a lost worker) and called "
                    f"{again.tool} on {server} with the same arguments again, at {_aware(first.at):%H:%M} and "
                    f"{_aware(again.at):%H:%M} UTC. If the tool isn't safe to repeat, check what it did twice."),
            agent_id=again.agent_id, agent_name=again.agent_name, job_id=again.job_id,
            thread_id=again.thread_id, dedupe_key=f"R12:{again.job_id}:{again.server_id}:{again.tool}",
            forever=True, evidence=[{"first": first.id, "again": again.id, "args": (again.args or "")[:300]}]))
    return out
