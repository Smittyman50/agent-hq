"""Notifications: requests and alerts for you, on MQTT, Telegram and (later) Discord.

Everything that wants your attention calls subagents.notify(event) with a small dict, as it
always has. Here that event becomes a Notice (a title, a body, a link and the decisions it
allows) and goes to every channel whose rules match its type and agent (Settings →
Notifications). The drivers in app/channels/ only move messages.

Chat channels also take your answers, from paired people only:
* a button decides the request with the same code the web UI calls (decide_approval,
  decide_request, ...), and a reply that starts with approve/deny does too, with the rest
  as your note;
* any other reply to a notice goes to that notice's conversation as your message;
* a message that isn't a reply goes to the channel's default agent, in the channel's chat;
* in a topic given to an agent (/agent <name> there, or /topics to make one per agent),
  it goes to that agent instead, in the topic's own conversation, and that agent's
  notices arrive in its topic.
The agent's answer to a turn you started from a chat goes back to that chat (or topic).

Deciding settles a request everywhere: whichever way you decide it (web UI, Telegram, ...),
every message sent about it is edited to show the outcome, and its buttons go away.
"""

from __future__ import annotations

import asyncio
import contextvars
import hmac
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic_ai import FunctionToolset, RunContext
from sqlmodel import select

from . import db, steering, titles
from .channels import CHAT_KINDS, ChannelError, address, driver_for
from .config import settings
from .models import (
    AgentDef,
    ChannelInbound,
    Notice,
    NoticeDelivery,
    NotificationChannel,
    NotificationRoute,
    SystemSetting,
    Thread,
    ToolApproval,
    WorkItem,
)

log = logging.getLogger("agent_hq.notifications")

# --------------------------------------------------------------------------- catalogue

# Every notice type, for the routing rules in the UI. "request": something to decide or
# answer; "info": worth knowing; "decision": the echo of a decision (mostly for MQTT).
TYPES: dict[str, dict[str, str]] = {
    "tool_approval": {"label": "Tool approvals", "group": "request"},
    "subagent_request": {"label": "Sub-agent requests", "group": "request"},
    "skill_proposal": {"label": "Skill proposals", "group": "request"},
    "profile_proposal": {"label": "Profile suggestions", "group": "request"},
    "knowledge_proposal": {"label": "Knowledge suggestions", "group": "request"},
    "goal_review": {"label": "Goals to confirm done", "group": "request"},
    "goal_proposal": {"label": "Goal proposals", "group": "request"},
    "goal_question": {"label": "Goal questions", "group": "request"},
    "desktop_request": {"label": "Desktop take-over requests", "group": "request"},
    "agent_alert": {"label": "Agent alerts", "group": "alert"},
    "budget_warning": {"label": "Budget warnings", "group": "alert"},
    "goal_blocked": {"label": "Blocked goals", "group": "info"},
    "delegation": {"label": "Work handed to another agent (reply to steer it)", "group": "info"},
    "skill_applied": {"label": "Skills applied (auto learning)", "group": "info"},
    "tool_approval_decision": {"label": "Tool approval decisions", "group": "decision"},
    "subagent_decision": {"label": "Sub-agent decisions", "group": "decision"},
}
# What a new Telegram or Discord channel gets: everything but the decision echoes.
# Frequent, so only for a rule that ticks them: a rule with no types ticked means all the others.
ON_REQUEST = {"delegation"}
DEFAULT_CHAT_TYPES = [t for t, v in TYPES.items() if v["group"] != "decision" and t not in ON_REQUEST]
SEVERITIES = ("info", "warning", "critical")
SEVERITY_ICON = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}

DEFAULTS: dict[str, Any] = {
    "alerts_per_hour": 10,   # send_alert calls per agent per hour
    "linger_minutes": 30,    # after you answer from a chat, later reports in that conversation go there too
}

APPROVE = {"approve", "done", "ready", "backlog"}
APPROVE_WORDS = {"approve", "approved", "yes", "y", "ok", "okay", "allow", "go", "confirm", "done"}
DENY_WORDS = {"deny", "denied", "no", "n", "reject", "stop", "refuse", "back"}
PAIR_MINUTES = 10

# Who is deciding, for the outcome line on every copy ("via Telegram (Alex)").
_via: contextvars.ContextVar[str] = contextvars.ContextVar("notice_via", default="in Agent HQ")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def get_settings() -> dict[str, Any]:
    with db.session() as s:
        row = s.get(SystemSetting, "notifications")
    return {**DEFAULTS, **(row.value if row else {})}


def save_settings(values: dict[str, Any]) -> dict[str, Any]:
    merged = {**get_settings(), **{k: v for k, v in values.items() if k in DEFAULTS}}
    with db.session() as s:
        row = s.get(SystemSetting, "notifications") or SystemSetting(key="notifications")
        row.value = merged
        s.add(row)
        s.commit()
    return merged


def link(path: str) -> str:
    return f"{settings.public_url}{path}" if settings.public_url else ""


# --------------------------------------------------------------------------- the default channel

def ensure_defaults() -> None:
    """Once: an MQTT channel standing in for the old built-in MQTT notifications, on if
    AHQ_MQTT_URL is set and they weren't turned off (Settings → Sub-agents used to have the
    switch). Deleting it afterwards sticks."""
    with db.session() as s:
        if s.get(SystemSetting, "notifications_seeded") is not None:
            return
        old = s.get(SystemSetting, "subagents")
        on = bool(settings.mqtt_url) and bool((old.value if old else {}).get("notify_mqtt", True))
        if s.exec(select(NotificationChannel).where(NotificationChannel.kind == "mqtt")).first() is None:
            ch = NotificationChannel(name="MQTT", kind="mqtt", enabled=on, decisions_allowed=False,
                                     config={"topic": ""})
            s.add(ch)
            s.add(NotificationRoute(channel_id=ch.id, types=[], agent_ids=[]))
        s.add(SystemSetting(key="notifications_seeded", value={"at": _now().isoformat()}))
        try:
            s.commit()
        except Exception:  # another process got there first
            s.rollback()


_seeded_for: int | None = None


def _ensure_once() -> None:
    """ensure_defaults, once per database this process uses."""
    global _seeded_for
    if _seeded_for != id(db.engine()):
        ensure_defaults()
        _seeded_for = id(db.engine())


# --------------------------------------------------------------------------- building a notice

def _goal(goal_id: str | None) -> WorkItem | None:
    if not goal_id:
        return None
    with db.session() as s:
        return s.get(WorkItem, goal_id)


def _cut(text: Any, n: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= n else text[:n].rstrip() + "…"


def describe(event: dict[str, Any]) -> Notice:
    """Turn an event (what subagents.notify is given) into a notice."""
    t = event.get("type", "")
    agent = event.get("agent") or ""
    n = Notice(type=t, agent_name=agent, link=event.get("link") or "", thread_id=event.get("thread_id"),
               event=json.loads(json.dumps(event, default=str)))
    approve_deny = [{"id": "approve", "label": "✅ Approve"}, {"id": "deny", "label": "❌ Deny"}]
    if t == "tool_approval":
        n.ref_kind, n.ref_id = t, event.get("approval_id", "")
        n.title = f"{agent} wants to run {event.get('tool')} on {event.get('server')}"
        args = event.get("args")
        if args is None and n.ref_id:
            with db.session() as s:
                row = s.get(ToolApproval, n.ref_id)
            args = (row.args if row else {}) or {}
        lines = [f"Why: {event['reason']}"] if event.get("reason") else []
        lines += [f"{k}: {_cut(v, 600)}" for k, v in (args or {}).items()]
        n.body = _cut("\n".join(lines), 2500)
        n.actions = approve_deny
    elif t == "subagent_request":
        n.ref_kind, n.ref_id = t, event.get("request_id", "")
        subs = event.get("subagents") or []
        n.title = f"{agent} asks for {len(subs)} sub-agent{'s' if len(subs) != 1 else ''}"
        lines = [_cut(event.get("why"), 800)]
        lines += [f"• {r.get('role')}: {_cut(r.get('purpose'), 160)} ({r.get('label') or 'own model'}, "
                  f"~{r.get('est_minutes')} min)" for r in subs]
        lines.append(f"About {event.get('total_minutes')} model-minutes; grant for {event.get('hours')} h. "
                     "To change the terms, decide it in Agent HQ.")
        n.body = "\n".join(x for x in lines if x)
        n.actions = [{"id": "approve", "label": "✅ Approve as asked"}, {"id": "deny", "label": "❌ Deny"}]
    elif t == "skill_proposal":
        n.ref_kind, n.ref_id = t, event.get("proposal_id", "")
        what = "a change to the skill" if event.get("revision") else "a new skill"
        n.title = f"{agent} proposes {what}: {event.get('title') or event.get('skill')}"
        n.body = _cut(event.get("reason"), 1500)
        n.actions = [{"id": "approve", "label": "✅ Approve"}, {"id": "deny", "label": "❌ Reject"}]
    elif t == "profile_proposal":
        n.ref_kind, n.ref_id = t, event.get("proposal_id", "")
        n.title = f"{agent} suggests adding to your profile"
        n.body = _cut(event.get("text"), 1500)
        n.actions = [{"id": "approve", "label": "✅ Add it"}, {"id": "deny", "label": "❌ Reject"}]
    elif t == "knowledge_proposal":
        n.ref_kind, n.ref_id = t, event.get("proposal_id", "")
        n.title = f"{agent} suggests adding “{event.get('title')}” to {event.get('collection')}"
        n.body = "Read it in Agent HQ before approving, or reject it here."
        n.actions = [{"id": "approve", "label": "✅ Add it"}, {"id": "deny", "label": "❌ Reject"}]
    elif t in ("goal_review", "goal_proposal", "goal_question", "goal_blocked"):
        g = _goal(event.get("goal_id"))
        n.thread_id = n.thread_id or (g.thread_id if g else None)
        title = event.get("title") or (g.title if g else "")
        n.ref_kind, n.ref_id = t, event.get("goal_id", "")
        if t == "goal_review":
            n.title = f"{agent} says this goal is done: {title}"
            n.body = _cut(event.get("evidence"), 2500)
            n.actions = [{"id": "done", "label": "✅ Confirm done"}, {"id": "deny", "label": "↩️ Send back"}]
        elif t == "goal_proposal":
            n.title = f"{event.get('proposed_by') or agent} proposes a goal: {title}"
            n.body = _cut(event.get("reason"), 2000)
            n.actions = [{"id": "ready", "label": "✅ To Ready"}, {"id": "backlog", "label": "📥 To Backlog"},
                         {"id": "deny", "label": "❌ Reject"}]
        elif t == "goal_question":
            n.title = f"{agent} needs you: {title}"
            n.body = _cut(event.get("question"), 2500) + "\n\nReply to this message to answer."
        else:
            n.title = f"Goal blocked: {title}"
            n.body = _cut(event.get("reason"), 1500)
    elif t == "desktop_request":
        n.title = f"{agent} needs you on its desktop"
        n.body = _cut(event.get("reason"), 1500) + "\n\nTake over in Agent HQ, then hand it back."
    elif t == "agent_alert":
        sev = event.get("severity") if event.get("severity") in SEVERITIES else "warning"
        n.severity = sev
        n.title = f"{SEVERITY_ICON[sev]} {agent}"
        n.body = _cut(event.get("text"), 3500)
    elif t == "budget_warning":
        n.severity = "critical" if event.get("severity") == "critical" else "warning"
        n.ref_kind, n.ref_id = t, event.get("budget_id", "")
        n.title = f"{SEVERITY_ICON[n.severity]} Budget: {event.get('target')} at {float(event.get('pct') or 0):.0f}%"
        n.body = _cut(event.get("text"), 1500)
    elif t == "delegation":
        n.ref_kind, n.ref_id = "job", event.get("job_id", "")
        n.title = f"{event.get('from') or 'An agent'} handed work to {agent}"
        n.body = _cut(event.get("task"), 800) + f"\n\nReply to this message to steer {agent} while it works."
    elif t == "skill_applied":
        n.title = f"{agent} added the skill {event.get('skill')} (v{event.get('version')})"
    elif t == "tool_approval_decision":
        n.title = f"{event.get('tool')} for {agent}: {event.get('status')}"
        n.body = _cut(event.get("note"), 500)
    elif t == "subagent_decision":
        n.title = f"{agent}'s sub-agent request: {event.get('status')}"
        n.body = _cut(event.get("note"), 500)
    else:
        n.title = t.replace("_", " ").capitalize() + (f" ({agent})" if agent else "")
    if not n.link and n.thread_id:
        n.link = link(f"/chat/{n.thread_id}")
    return n


# --------------------------------------------------------------------------- routing

def _rank(sev: str) -> int:
    return SEVERITIES.index(sev) if sev in SEVERITIES else 1


def matches(route: NotificationRoute, notice: Notice, agent_names: dict[str, str]) -> bool:
    if not route.enabled:
        return False
    if notice.type not in route.types if route.types else notice.type in ON_REQUEST:
        return False
    if route.agent_ids:
        names = {agent_names.get(a) for a in route.agent_ids}
        if notice.agent_name not in names:
            return False
    if notice.type == "agent_alert" and _rank(notice.severity) < _rank(route.min_severity):
        return False
    return True


def channels_for(notice: Notice) -> list[NotificationChannel]:
    with db.session() as s:
        chans = s.exec(select(NotificationChannel).where(NotificationChannel.enabled == True)).all()  # noqa: E712
        routes = s.exec(select(NotificationRoute)).all()
        names = {a.id: a.name for a in s.exec(select(AgentDef)).all()}
    by_channel: dict[str, list[NotificationRoute]] = {}
    for r in routes:
        by_channel.setdefault(r.channel_id, []).append(r)
    return [c for c in chans if any(matches(r, notice, names) for r in by_channel.get(c.id, []))]


def destinations(ch: NotificationChannel, notice: Notice | None = None) -> list[str]:
    """Where a channel's notices go: each paired chat, once (MQTT: its one topic). A notice
    from an agent that has a topic in that chat goes to its topic."""
    if ch.kind not in CHAT_KINDS:
        return [""]
    own: dict[str, str] = {}
    if notice is not None and notice.agent_name and ch.topics:
        with db.session() as s:
            agent = s.exec(select(AgentDef).where(AgentDef.name == notice.agent_name)).first()
        if agent is not None:
            own = {str(t["chat_id"]): str(t["topic_id"]) for t in ch.topics if t.get("agent_id") == agent.id}
    seen: list[str] = []
    for p in ch.paired or []:
        c = str(p.get("chat_id") or "")
        c = address(c, own.get(c)) if c else ""
        if c and c not in seen:
            seen.append(c)
    return seen


# --------------------------------------------------------------------------- topics

def topic_of(ch: NotificationChannel, chat_id: str, topic_id: str) -> dict[str, Any] | None:
    return next((t for t in ch.topics or [] if str(t.get("chat_id")) == str(chat_id)
                 and str(t.get("topic_id")) == str(topic_id)), None)


def set_topic(channel_id: str, chat_id: str, topic_id: str, agent_id: str | None,
              name: str = "", thread_id: str | None = None) -> None:
    """Give a topic to an agent (None: take it away)."""
    with db.session() as s:
        row = s.get(NotificationChannel, channel_id)
        if row is None:
            return
        keep = [t for t in row.topics or [] if not (str(t.get("chat_id")) == str(chat_id)
                                                    and str(t.get("topic_id")) == str(topic_id))]
        if agent_id:
            keep.append({"chat_id": str(chat_id), "topic_id": str(topic_id), "agent_id": agent_id,
                         "thread_id": thread_id, "name": name})
        row.topics = keep
        s.add(row)
        s.commit()


TOPIC_GAP = 0.5      # seconds between topics made by /topics
TOPIC_TRIES = 3      # a topic that fails to be made (unreachable, rate limit) is tried this often
TOPIC_RETRY = 2.0    # seconds before the next try (Telegram's retry_after when it gives one)


async def _with_retries(make):
    """Retry what's worth retrying: Telegram unreachable, or asking us to slow down (429)."""
    for attempt in range(TOPIC_TRIES):
        try:
            return await make()
        except ChannelError as e:
            code = getattr(e, "code", None)
            if attempt == TOPIC_TRIES - 1 or not (code is None or code == 429 or code >= 500):
                raise
            await asyncio.sleep(min(getattr(e, "retry_after", None) or TOPIC_RETRY * (attempt + 1), 30))


def _agent_named(name: str) -> AgentDef | None:
    with db.session() as s:
        for a in s.exec(select(AgentDef).where(AgentDef.enabled == True)).all():  # noqa: E712
            if a.name.lower() == name.strip().lstrip("@").lower():
                return a
    return None


async def dispatch(event: dict[str, Any]) -> bool:
    """Store the notice and send it to every channel whose rules match. Best effort: a
    channel that fails is noted on the channel and in the delivery log. True if it went
    somewhere."""
    _ensure_once()
    notice = describe({**event, "at": event.get("at") or _now().isoformat()})
    targets = channels_for(notice)
    if not targets:
        return False
    with db.session() as s:
        s.add(notice)
        s.commit()
        s.refresh(notice)
    results = await asyncio.gather(*(deliver(notice, ch) for ch in targets), return_exceptions=True)
    return any(r is True for r in results)


async def deliver(notice: Notice, ch: NotificationChannel, chat_ids: list[str] | None = None) -> bool:
    try:
        drv = driver_for(ch)
    except ChannelError as e:
        _record(notice, ch, "", "", str(e))
        return False
    ok = False
    for chat_id in (destinations(ch, notice) if chat_ids is None else chat_ids):
        try:
            async with asyncio.timeout(30):
                sent = await drv.send(notice, chat_id, decisions=ch.decisions_allowed)
            *parts, mid = sent if isinstance(sent, list) and sent else [sent]
            for part in parts:  # so a reply to any part of a long answer is a reply to it
                _record(notice, ch, chat_id, part, status="part")
            _record(notice, ch, chat_id, mid or "")
            ok = True
        except Exception as e:
            log.warning("notice %s to channel %s failed: %s", notice.type, ch.name, e)
            _record(notice, ch, chat_id, "", str(e) or type(e).__name__)
    return ok


def _record(notice: Notice, ch: NotificationChannel, chat_id: str, message_id: str, error: str = "",
            status: str = "") -> None:
    with db.session() as s:
        s.add(NoticeDelivery(notice_id=notice.id, channel_id=ch.id, chat_id=str(chat_id),
                             message_id=str(message_id), status=status or ("failed" if error else "sent"),
                             error=error[:500]))
        row = s.get(NotificationChannel, ch.id)
        if row is not None:
            if error:
                row.last_error = error[:500]
            else:
                row.last_error, row.last_ok_at = "", _now()
            s.add(row)
        s.commit()


# --------------------------------------------------------------------------- settling

OUTCOME = {"approved": "✅ Approved", "applied": "✅ Approved", "denied": "❌ Denied",
           "rejected": "❌ Rejected", "done": "✅ Confirmed done", "sent_back": "↩️ Sent back",
           "ready": "✅ Approved to Ready", "backlog": "📥 Approved to Backlog",
           "dropped": "❌ Rejected", "expired": "⌛ Expired", "gone": "No longer pending"}


async def settled(ref_kind: str, ref_id: str, status: str) -> None:
    """A request was decided (anywhere): edit every message about it. Never raises."""
    try:
        outcome = f"{OUTCOME.get(status, status.capitalize())} {_via.get()}".strip()
        with db.session() as s:
            notices = s.exec(select(Notice).where(Notice.ref_kind == ref_kind, Notice.ref_id == ref_id,
                                                  Notice.status == "open")).all()
            for n in notices:
                n.status, n.outcome, n.settled_at = "settled", outcome, _now()
                s.add(n)
            s.commit()
            for n in notices:
                s.refresh(n)
            ids = [n.id for n in notices]
            sent = s.exec(select(NoticeDelivery).where(NoticeDelivery.notice_id.in_(ids),
                                                       NoticeDelivery.message_id != "")).all() if ids else []
            chans = {c.id: c for c in s.exec(select(NotificationChannel)).all()}
        by_id = {n.id: n for n in notices}
        jobs = []
        for d in sent:
            ch = chans.get(d.channel_id)
            if ch is None or not ch.enabled:
                continue
            jobs.append(_settle_one(ch, by_id[d.notice_id], d))
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
    except Exception:
        log.warning("couldn't settle %s %s", ref_kind, ref_id, exc_info=True)


async def _settle_one(ch: NotificationChannel, n: Notice, d: NoticeDelivery) -> None:
    try:
        async with asyncio.timeout(20):
            await driver_for(ch).settle(n, d.chat_id, d.message_id)
    except Exception as e:
        log.info("couldn't edit notice %s on %s: %s", n.id, ch.name, e)


# --------------------------------------------------------------------------- inbound

@dataclass
class Sender:
    user_id: str
    chat_id: str
    name: str = ""
    topic_id: str = ""  # a topic in the chat (Telegram forum topics); "" = General / none

    @property
    def where(self) -> str:
        """The address answers go to: the chat, or the topic in it."""
        return address(self.chat_id, self.topic_id)


@dataclass
class Reply:
    text: str = ""
    ack: bool = False


def _channel(channel_id: str) -> NotificationChannel | None:
    with db.session() as s:
        return s.get(NotificationChannel, channel_id)


def _log_in(channel_id: str, kind: str, sender: Sender, detail: str = "", *,
            notice_id: str | None = None, thread_id: str | None = None) -> None:
    with db.session() as s:
        s.add(ChannelInbound(channel_id=channel_id, kind=kind, sender_id=sender.user_id[:64],
                             sender_name=sender.name[:120], notice_id=notice_id, thread_id=thread_id,
                             detail=detail[:1000]))
        s.commit()
    log.info("channel %s: %s from %s (%s) %s", channel_id, kind, sender.name, sender.user_id, detail[:120])


def is_paired(ch: NotificationChannel, sender: Sender) -> bool:
    return any(str(p.get("user_id")) == sender.user_id for p in ch.paired or [])


def new_pairing_code(channel_id: str) -> tuple[str, datetime]:
    code = secrets.token_hex(4).upper()
    until = _now() + timedelta(minutes=PAIR_MINUTES)
    with db.session() as s:
        ch = s.get(NotificationChannel, channel_id)
        if ch is None:
            raise LookupError("no such channel")
        ch.pairing_code, ch.pairing_expires_at = code, until
        s.add(ch)
        s.commit()
    return code, until


def _try_pair(ch: NotificationChannel, sender: Sender, code: str) -> bool:
    if not (ch.pairing_code and code):
        return False
    if (_aware(ch.pairing_expires_at) or _now()) < _now():
        return False
    if not hmac.compare_digest(ch.pairing_code.upper(), code.strip().upper()):
        return False
    with db.session() as s:
        row = s.get(NotificationChannel, ch.id)
        paired = [p for p in (row.paired or []) if str(p.get("user_id")) != sender.user_id]
        paired.append({"user_id": sender.user_id, "chat_id": sender.chat_id, "name": sender.name,
                       "paired_at": _now().isoformat()})
        row.paired, row.pairing_code, row.pairing_expires_at = paired, None, None
        s.add(row)
        s.commit()
    return True


def _delivery(channel_id: str, chat_id: str, message_id: str) -> tuple[NoticeDelivery | None, Notice | None]:
    with db.session() as s:
        d = s.exec(select(NoticeDelivery).where(NoticeDelivery.channel_id == channel_id,
                                                NoticeDelivery.chat_id == chat_id,
                                                NoticeDelivery.message_id == message_id)).first()
        n = s.get(Notice, d.notice_id) if d else None
    return d, n


def _word(text: str) -> tuple[str, str]:
    """('approve'|'deny'|'', the rest as a note) from a reply like 'no, use pve2'."""
    head, _, rest = text.strip().partition(" ")
    w = head.strip(".,:;!-—").lower()
    if w in APPROVE_WORDS:
        return "approve", rest.strip(" ,:;-—")
    if w in DENY_WORDS:
        return "deny", rest.strip(" ,:;-—")
    return "", text


class Inbox:
    """What chat channels hand their incoming updates to. Lives in the API process."""

    def __init__(self, rt) -> None:
        self.rt = rt

    # -- bookkeeping the drivers use
    async def get_offset(self, channel_id: str) -> int | None:
        v = await self.rt.broker.r.get(f"ahq:channel:{channel_id}:offset")
        return int(v) if v else None

    async def set_offset(self, channel_id: str, offset: int) -> None:
        await self.rt.broker.r.set(f"ahq:channel:{channel_id}:offset", offset)

    async def channel_ok(self, channel_id: str) -> None:
        with db.session() as s:
            row = s.get(NotificationChannel, channel_id)
            if row is not None and (row.last_error or not row.last_ok_at
                                    or _now() - _aware(row.last_ok_at) > timedelta(minutes=5)):
                row.last_error, row.last_ok_at = "", _now()
                s.add(row)
                s.commit()

    async def channel_error(self, channel_id: str, error: str) -> None:
        log.warning("channel %s: %s", channel_id, error)
        with db.session() as s:
            row = s.get(NotificationChannel, channel_id)
            if row is not None and row.last_error != error[:500]:
                row.last_error = error[:500]
                s.add(row)
                s.commit()

    # -- buttons
    async def on_action(self, channel_id: str, sender: Sender, notice_id: str, action: str) -> str:
        ch = _channel(channel_id)
        if ch is None or not ch.enabled:
            return "This channel is off."
        if not is_paired(ch, sender):
            _log_in(channel_id, "refused", sender, f"button {action} on {notice_id}", notice_id=notice_id)
            return "You're not paired with this Agent HQ."
        with db.session() as s:
            n = s.get(Notice, notice_id)
        if n is None:
            return "That notice is gone."
        return await self._decide(ch, sender, n, action, "")

    async def _decide(self, ch: NotificationChannel, sender: Sender, n: Notice, action: str, note: str) -> str:
        if not ch.decisions_allowed:
            _log_in(ch.id, "refused", sender, f"{action} on {n.type} (decisions are off)", notice_id=n.id)
            return "Decisions are turned off for this channel: decide it in Agent HQ."
        if n.status != "open":
            return n.outcome or "Already decided."
        if action not in {a["id"] for a in n.actions}:
            return "That isn't a choice for this request."
        if n.thread_id:  # before deciding: the turn it wakes may answer at once
            await self.linger(n.thread_id, ch.id, sender.where)
        via = f"via {ch.name}" + (f" ({sender.name})" if sender.name else "")
        token = _via.set(via)
        try:
            result = await self._apply(n, action, note)
        except LookupError:
            await settled(n.ref_kind, n.ref_id, "gone")
            result = "That request no longer exists."
        except ValueError as e:  # already decided, expired, not pending (WorkError is one too)
            await settled(n.ref_kind, n.ref_id, "gone")
            result = f"Not done: {e}"
        finally:
            _via.reset(token)
        _log_in(ch.id, "decision", sender, f"{n.type} {n.ref_id}: {action}"
                + (f" — {note}" if note else "") + f" → {result}", notice_id=n.id, thread_id=n.thread_id)
        return result

    async def _apply(self, n: Notice, action: str, note: str) -> str:
        rt, ok, kind = self.rt, action in APPROVE, n.ref_kind
        if kind == "tool_approval":
            r = await rt.decide_approval(n.ref_id, ok, note=note)
            return f"{r.status.capitalize()}."
        if kind == "subagent_request":
            r = await rt.decide_request(n.ref_id, ok, note=note)
            return f"{r.status.capitalize()}."
        if kind == "skill_proposal":
            r = await rt.decide_skill_proposal(n.ref_id, ok, note=note, by=_via.get())
            return f"{r.status.capitalize()}."
        if kind == "profile_proposal":
            r = await rt.decide_profile_proposal(n.ref_id, ok, note=note)
            return f"{r.status.capitalize()}."
        if kind == "knowledge_proposal":
            r = await rt.decide_knowledge_proposal(n.ref_id, ok, note=note)
            return f"{r.status.capitalize()}."
        if kind == "goal_review":
            from . import workitems

            await workitems.review_and_record(rt, n.ref_id, ok, note)
            return "Confirmed done." if ok else "Sent back."
        if kind == "goal_proposal":
            from . import workitems

            await workitems.proposal_and_record(rt, n.ref_id, ok, ready=action == "ready", note=note)
            return {"ready": "Approved to Ready.", "backlog": "Approved to Backlog."}.get(action, "Rejected.")
        raise LookupError("nothing to decide")

    # -- messages
    async def on_message(self, channel_id: str, sender: Sender, text: str, *, reply_to: str | None,
                         message_id: str, has_files: bool = False) -> Reply | None:
        ch = _channel(channel_id)
        if ch is None or not ch.enabled:
            return None
        text = (text or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@", 1)[0].lower() if cmd.startswith("/") else ""
        if not is_paired(ch, sender):
            if cmd in ("/start", "/pair") and _try_pair(ch, sender, arg):
                _log_in(channel_id, "pairing", sender, f"paired chat {sender.chat_id}")
                return Reply("Paired with Agent HQ. Requests and alerts will come here; reply to one "
                             "to answer it, or just write to talk to "
                             + (_agent_name(ch.default_agent_id) or "your agents") + ".")
            _log_in(channel_id, "refused", sender, _cut(text, 200))
            return None  # strangers get nothing back: no hint that anything is here
        if cmd in ("/start", "/pair"):
            return Reply("You're already paired.")
        if cmd == "/help":
            return Reply(HELP)
        topic = topic_of(ch, sender.chat_id, sender.topic_id) if sender.topic_id else None
        if topic is not None and _agent_name(topic.get("agent_id")) is None:
            topic = None  # its agent was turned off: the default agent answers there for now
        if cmd == "/agent":
            return self._agent_cmd(ch, sender, arg)
        now = cmd == "/now"
        if now:
            text = arg.strip()
            if not text:
                return Reply("Write the message after it: /now use the staging server instead.")
        if cmd == "/topics":
            return Reply(await self._make_topics(ch, sender))
        if cmd == "/new" and topic is not None:
            self.new_topic_chat(ch, topic)
            return Reply(f"New conversation with {_agent_name(topic['agent_id'])}.")
        if cmd == "/new":
            if _agent_name(ch.default_agent_id) is None:
                return Reply("No default agent is set for this channel (Settings → Notifications).")
            self.new_chat(ch)
            return Reply(f"New conversation with {_agent_name(ch.default_agent_id)}.")
        if has_files and not text:
            return Reply("Only text for now: send files in Agent HQ.")
        if not text:
            return None
        if reply_to:
            _, n = _delivery(channel_id, sender.where, reply_to)
            if n is not None:
                return await self._reply_to_notice(ch, sender, n, text, message_id, now=now)
        if topic is not None:
            tid = topic.get("thread_id") if _thread_live(topic.get("thread_id")) else self.new_topic_chat(ch, topic)
            await self._post(ch, sender, tid, text, message_id, now=now)
            _log_in(channel_id, "chat", sender, _cut(text, 300), thread_id=tid)
            return Reply(ack=True)
        if not ch.default_agent_id or _agent_name(ch.default_agent_id) is None:
            return Reply("Reply to a notice to answer it. To chat with an agent from here, set a "
                         "default agent for this channel in Settings → Notifications.")
        tid = ch.chat_thread_id if _thread_live(ch.chat_thread_id) else self.new_chat(ch)
        await self._post(ch, sender, tid, text, message_id, now=now)
        _log_in(channel_id, "chat", sender, _cut(text, 300), thread_id=tid)
        return Reply(ack=True)

    async def _reply_to_notice(self, ch: NotificationChannel, sender: Sender, n: Notice, text: str,
                               message_id: str, *, now: bool = False) -> Reply:
        if n.actions and n.status == "open":
            word, note = _word(text)
            if not word:
                return Reply("Use the buttons, or reply starting with approve or deny (a note can follow).")
            action = "deny" if word == "deny" else next(
                (a["id"] for a in n.actions if a["id"] in APPROVE), "approve")
            return Reply(await self._decide(ch, sender, n, action, note))
        if not n.thread_id or not _thread_live(n.thread_id):
            return Reply("That conversation is gone. Write without replying to talk to "
                         + (_agent_name(ch.default_agent_id) or "an agent") + ".")
        if n.ref_kind == "job" and await self._steer(ch, sender, n, text, message_id, now=now):
            return Reply(ack=True)
        await self._post(ch, sender, n.thread_id, text, message_id, now=now, reply_to=n.message_id or None)
        _log_in(ch.id, "reply", sender, _cut(text, 300), notice_id=n.id, thread_id=n.thread_id)
        return Reply(ack=True)

    async def _steer(self, ch: NotificationChannel, sender: Sender, n: Notice, text: str,
                     message_id: str, *, now: bool) -> bool:
        """A reply about work handed to an agent goes to that agent while it works. False:
        it has finished, so the reply goes to the conversation like any other."""
        from .runtime import SteerError

        try:
            await self.rt.steer_job(n.ref_id, text, now=now, channel_id=ch.id, chat_id=sender.where,
                                    channel_message_id=message_id, via=ch.name)
        except SteerError:
            return False
        await self.linger(n.thread_id, ch.id, sender.where)
        _log_in(ch.id, "steer", sender, _cut(text, 300), notice_id=n.id, thread_id=n.thread_id)
        return True

    async def _post(self, ch: NotificationChannel, sender: Sender, thread_id: str, text: str,
                    message_id: str, *, now: bool = False, reply_to: str | None = None) -> None:
        """`reply_to`: the agent's message in the conversation this answers, if known."""
        await self.rt.enqueue_turn(thread_id, text, steer=True, now=now, reply_to=reply_to, channel_id=ch.id, chat_id=sender.where,
                                   channel_message_id=message_id, via=ch.name)
        await self.linger(thread_id, ch.id, sender.where)

    def _agent_cmd(self, ch: NotificationChannel, sender: Sender, arg: str) -> Reply:
        """/agent <name> in a topic: that agent answers there. /agent none: the default again."""
        if not sender.topic_id:
            return Reply("Send /agent <name> inside a topic to give that topic to an agent. "
                         "Or send /topics here to make a topic for every agent.")
        arg = arg.strip()
        current = topic_of(ch, sender.chat_id, sender.topic_id)
        if not arg:
            who = _agent_name(current["agent_id"]) if current else None
            return Reply(f"This topic talks to {who}." if who else
                         "This topic isn't given to an agent: send /agent <name> here.")
        if arg.lower() in ("none", "off", "default"):
            set_topic(ch.id, sender.chat_id, sender.topic_id, None)
            _log_in(ch.id, "topic", sender, f"topic {sender.topic_id}: no agent")
            return Reply("This topic now goes to " + (_agent_name(ch.default_agent_id) or "nobody")
                         + ", the channel's default agent.")
        agent = _agent_named(arg)
        if agent is None:
            return Reply(f"No enabled agent is called {arg}.")
        set_topic(ch.id, sender.chat_id, sender.topic_id, agent.id, agent.name)
        _log_in(ch.id, "topic", sender, f"topic {sender.topic_id}: {agent.name}")
        return Reply(f"This topic now talks to {agent.name}. Its notices will come here too.")

    async def _make_topics(self, ch: NotificationChannel, sender: Sender) -> str:
        """/topics: a topic for every enabled agent that hasn't one in this chat yet."""
        with db.session() as s:
            agents = s.exec(select(AgentDef).where(AgentDef.enabled == True)  # noqa: E712
                            .order_by(AgentDef.name)).all()
        have = {t.get("agent_id") for t in ch.topics or [] if str(t.get("chat_id")) == sender.chat_id}
        todo = [a for a in agents if a.id not in have]
        if not todo:
            return "Every agent already has a topic here."
        made: list[str] = []
        failed: list[tuple[str, ChannelError]] = []
        drv = driver_for(ch)
        for i, a in enumerate(todo):
            if i:
                await asyncio.sleep(TOPIC_GAP)  # Telegram rate-limits making topics in a burst
            try:
                topic_id = await _with_retries(lambda name=a.name: drv.create_topic(sender.chat_id, name))
            except ChannelError as e:
                failed.append((a.name, e))
                continue
            set_topic(ch.id, sender.chat_id, topic_id, a.id, a.name)
            made.append(a.name)
        if made:
            _log_in(ch.id, "topic", sender, "made topics for " + ", ".join(made))
        out = [f"Made a topic for {', '.join(made)}. Write in one to talk to that agent."] if made else []
        if failed:
            out.append("Couldn't make a topic for " + "; ".join(f"{n} ({e})" for n, e in failed) + ".")
            if any(getattr(e, "code", None) in (400, 403) for _, e in failed):
                out.append("Check that Topics is on for this group and the bot is an admin that can "
                           "manage topics.")
            out.append("Send /topics again to try those once more: agents with a topic are skipped.")
        return " ".join(out)

    def new_topic_chat(self, ch: NotificationChannel, topic: dict[str, Any]) -> str:
        name = _agent_name(topic["agent_id"]) or "agent"
        with db.session() as s:
            t = Thread(agent_id=topic["agent_id"], title=titles.default_title(name))
            s.add(t)
            s.commit()
            s.refresh(t)
            tid = t.id
        set_topic(ch.id, topic["chat_id"], topic["topic_id"], topic["agent_id"], name, tid)
        return tid

    def new_chat(self, ch: NotificationChannel) -> str:
        name = _agent_name(ch.default_agent_id) or "agent"
        with db.session() as s:
            t = Thread(agent_id=ch.default_agent_id, title=titles.default_title(name))
            s.add(t)
            s.commit()
            s.refresh(t)
            row = s.get(NotificationChannel, ch.id)
            row.chat_thread_id = t.id
            s.add(row)
            s.commit()
            return t.id

    async def linger(self, thread_id: str, channel_id: str, chat_id: str) -> None:
        minutes = int(get_settings().get("linger_minutes") or 0)
        if minutes > 0:
            await self.rt.broker.r.set(f"ahq:channel:linger:{thread_id}",
                                       json.dumps({"channel_id": channel_id, "chat_id": chat_id}),
                                       ex=minutes * 60)


HELP = ("Agent HQ\n"
        "• Buttons decide requests. Or reply to a request with approve or deny, and a note after it.\n"
        "• Reply to any other notice or agent message to continue that conversation. In a chat with "
        "several agents, the one you reply to answers.\n"
        "• Write without replying to talk to this channel's default agent.\n"
        "• If an agent is working, your message waits for its next action. /now <message> interrupts it "
        "instead; as a reply, it interrupts the agent you're replying about.\n"
        "• /new starts a new conversation with it (!new on Discord).\n"
        "• In a group with Topics: /topics makes a topic for every agent, and /agent <name> in "
        "a topic gives it to that agent. Write in an agent's topic to talk to it.")


def _agent_name(agent_id: str | None) -> str | None:
    if not agent_id:
        return None
    with db.session() as s:
        a = s.get(AgentDef, agent_id)
    return a.name if a and a.enabled else None


def _thread_live(thread_id: str | None) -> bool:
    if not thread_id:
        return False
    with db.session() as s:
        t = s.get(Thread, thread_id)
    return t is not None and t.deleted_at is None


# --------------------------------------------------------------------------- replies back

# Turns whose replies don't follow you to a chat even while a conversation lingers there:
# they start on their own and would turn a chat into a feed.
NOT_LINGERING = {"goal", "mqtt", "webhook", "schedule"}


async def reply_back(rt, thread_id: str, job, text: str, agent_name: str, *, message_id: str = "") -> None:
    """After a turn: send the agent's reply to the chat it should go to, if any. Never raises.

    * a turn you started from a chat: back to that chat;
    * any turn in a channel's own chat (its default agent's conversation): to its chats;
    * a background report or decision follow-up shortly after you answered from a chat
      (linger_minutes): to that chat."""
    try:
        meta = job.meta or {}
        targets: dict[tuple[str, str], str | None] = {}
        if meta.get("channel_id"):
            targets[(meta["channel_id"], str(meta.get("chat_id") or ""))] = meta.get("channel_message_id")
        else:
            with db.session() as s:
                own = s.exec(select(NotificationChannel).where(
                    NotificationChannel.chat_thread_id == thread_id)).all()
            for ch in own:
                for c in destinations(ch):
                    targets[(ch.id, c)] = None
            with db.session() as s:
                chats = s.exec(select(NotificationChannel).where(
                    NotificationChannel.kind.in_(CHAT_KINDS))).all()
            for ch in chats:
                for t in ch.topics or []:
                    if t.get("thread_id") == thread_id:
                        targets[(ch.id, address(t["chat_id"], t["topic_id"]))] = None
            if not targets and meta.get("kind") not in NOT_LINGERING:
                raw = await rt.broker.r.get(f"ahq:channel:linger:{thread_id}")
                if raw:
                    v = json.loads(raw)
                    targets[(v["channel_id"], str(v.get("chat_id") or ""))] = None
        # A chat you wrote from while this turn was already running gets the reply too.
        for row in steering.picked_up(job.id):
            m = row.meta or {}
            if m.get("channel_id"):
                targets.setdefault((m["channel_id"], str(m.get("chat_id") or "")), m.get("channel_message_id"))
        if not targets:
            return
        notice = Notice(type="agent_reply", thread_id=thread_id, message_id=message_id, agent_name=agent_name, title=agent_name,
                        body=text or "(no reply)", link=link(f"/chat/{thread_id}"))
        with db.session() as s:
            s.add(notice)
            s.commit()
            s.refresh(notice)
        for (channel_id, chat_id), _reply_to in targets.items():
            ch = _channel(channel_id)
            if ch is None or not ch.enabled or not chat_id:
                continue
            await deliver(notice, ch, [chat_id])
    except Exception:
        log.warning("couldn't send the reply in %s back to its chat", thread_id, exc_info=True)


# --------------------------------------------------------------------------- alerts (agent tool)

ALERT_RULES = (
    "## Alerts\n"
    "send_alert pings the user on their phone (Telegram, Discord or MQTT, whatever they set up). "
    "Use it only for something they should know about now: an outage, a failure that needs them, "
    "a finding they asked to be told about. Not for routine results, progress or anything you're "
    "reporting in this conversation anyway. Put the essentials in the message itself (what, where, "
    "how bad, what you recommend); they may read only that. They can reply to it, and the reply "
    "comes to this conversation.")


def alert_toolset(rt):
    from .models import Role

    async def send_alert(ctx: RunContext, message: str, severity: str = "warning") -> dict:
        """Alert the user on their phone now. They can reply, and the reply comes here.

        Args:
            message: What happened, where, how bad, and what you recommend, in a few lines.
            severity: info, warning or critical.
        """
        from .runtime import load_agent

        me = load_agent(ctx.deps.agent_id)
        message = (message or "").strip()
        if not message:
            return {"error": "say what the alert is about in message"}
        severity = severity if severity in SEVERITIES else "warning"
        per_hour = int(get_settings().get("alerts_per_hour") or 0)
        key = f"ahq:alerts:{me.id}:{_now():%Y%m%d%H}"
        n = await rt.broker.r.incr(key)
        await rt.broker.r.expire(key, 3700)
        if per_hour and n > per_hour:
            return {"status": "refused", "summary": f"Not sent: you've sent {per_hour} alerts this hour, "
                    "the most allowed. Report in this conversation instead."}
        thread_id = ctx.deps.thread_id
        await rt.save_message(thread_id, Role.event, f"{me.name} sent you an alert ({severity}): {message}",
                              agent_id=me.id, kind="agent_alert", severity=severity)
        from . import subagents

        sent = await subagents.notify({"type": "agent_alert", "agent": me.name, "severity": severity,
                                       "text": message, "thread_id": thread_id,
                                       "link": link(f"/chat/{thread_id}") if thread_id else ""})
        if not sent:
            return {"status": "not_delivered", "summary": "No notification channel takes this alert "
                    "(the user hasn't routed alerts anywhere). Report it in your reply."}
        return {"status": "sent", "summary": "The user was alerted. Mention it in one line."}

    return FunctionToolset([send_alert], id="alerts")


# --------------------------------------------------------------------------- listeners

KEEP_DAYS = 30


def prune(days: int = KEEP_DAYS) -> int:
    """Forget notices, deliveries and inbound log rows older than `days`. Replies to a
    message that old start a chat with the default agent instead."""
    from sqlalchemy import delete

    cutoff = _now() - timedelta(days=days)
    with db.session() as s:
        old = list(s.exec(select(Notice.id).where(Notice.created_at < cutoff)).all())
        for i in range(0, len(old), 500):
            part = old[i:i + 500]
            s.exec(delete(NoticeDelivery).where(NoticeDelivery.notice_id.in_(part)))
            s.exec(delete(Notice).where(Notice.id.in_(part)))
        s.exec(delete(ChannelInbound).where(ChannelInbound.at < cutoff))
        s.commit()
    return len(old)

class Listeners:
    """Runs one listener per enabled chat channel, in the API process. A Valkey lock per
    channel keeps two API processes from both reading one bot (Telegram allows one reader)."""

    def __init__(self, rt, refresh: float = 10) -> None:
        self.rt = rt
        self.inbox = Inbox(rt)
        self.refresh = refresh
        self.tasks: dict[str, tuple[str, asyncio.Task]] = {}

    @staticmethod
    def _fingerprint(ch: NotificationChannel) -> str:
        return json.dumps([ch.kind, ch.config], sort_keys=True, default=str)

    async def run(self) -> None:
        pruned = 0.0
        try:
            while True:
                if asyncio.get_running_loop().time() - pruned > 3600:
                    pruned = asyncio.get_running_loop().time()
                    try:
                        prune()
                    except Exception:
                        log.warning("couldn't prune old notices", exc_info=True)
                try:
                    with db.session() as s:
                        chans = s.exec(select(NotificationChannel).where(
                            NotificationChannel.enabled == True,  # noqa: E712
                            NotificationChannel.kind.in_(CHAT_KINDS))).all()
                    wanted = {c.id: c for c in chans}
                    for cid, (fp, task) in list(self.tasks.items()):
                        if cid not in wanted or fp != self._fingerprint(wanted[cid]) or task.done():
                            task.cancel()
                            # Let it let go of its lock first, so a restart takes over at once.
                            await asyncio.gather(task, return_exceptions=True)
                            del self.tasks[cid]
                    for cid, ch in wanted.items():
                        if cid not in self.tasks:
                            self.tasks[cid] = (self._fingerprint(ch), asyncio.create_task(self._hold(ch)))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("channel listeners: refresh failed")
                await asyncio.sleep(self.refresh)
        finally:
            for _, task in self.tasks.values():
                task.cancel()

    async def _hold(self, ch: NotificationChannel) -> None:
        lock = self.rt.broker.r.lock(f"ahq:lock:channel:{ch.id}", timeout=60, blocking_timeout=None)
        while not await lock.acquire(blocking=False):
            await asyncio.sleep(5)  # another API process listens; take over if it stops
        keeper = asyncio.create_task(self._keep(lock))
        listener = asyncio.create_task(driver_for(ch).listen(self.inbox))
        try:
            done, _ = await asyncio.wait({keeper, listener}, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if t.exception():
                    log.warning("channel %s listener stopped: %s", ch.name, t.exception())
        finally:
            keeper.cancel()
            listener.cancel()
            await asyncio.gather(keeper, listener, return_exceptions=True)
            try:
                await lock.release()
            except Exception:
                pass

    @staticmethod
    async def _keep(lock) -> None:
        while True:
            await asyncio.sleep(20)
            await lock.extend(60, replace_ttl=True)
