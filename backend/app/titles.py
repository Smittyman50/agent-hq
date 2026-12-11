"""Short titles for conversations, so the sidebar says what each chat is about.

A chat started from the UI or a chat channel is called "Chat with <agent>" until you give the agent something
to work on: as each turn starts, the summary model (Settings → Conversations, if you picked
one) or the agent's own model reads what you've said so far and names the chat in a few
words, alongside the work rather than after it. A greeting or small talk leaves the default
name for the next turn to try. If the model fails, what you asked is used instead.
Chats from before titles existed are named at start-up from their opening and first reply.
Scheduled and event chats keep the names they were given.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from sqlmodel import select

from . import db
from .models import AgentDef, Message, Role, Thread

log = logging.getLogger("agent_hq.titles")

MAX_CHARS = 60
RULES = """Name this conversation for a sidebar list. Reply with the title only: 3 to 7
words, no quotes, no trailing punctuation, no preamble. Name the subject (e.g. Wedding
venues near Roanoke, May 2028), not the fact that it's a conversation."""
EARLY_RULES = RULES + """
The agent hasn't answered yet. If the user hasn't asked for anything to be done or answered
yet (only a greeting, thanks or small talk), reply with NONE instead of a title."""
NONE = "NONE"
# A failed model names the chat from your message only when it reads like a request
MIN_FALLBACK_WORDS = 4

_tasks: set[asyncio.Task] = set()
_naming: set[str] = set()  # chats being named now: one namer per chat at a time


def default_title(agent_name: str) -> str:
    """What a new chat is called until it's named: the same wherever it started (the web UI,
    Telegram, Discord), so every chat gets a title that says what it's about."""
    return f"Chat with {agent_name}"


def needs_title(t: Thread) -> bool:
    return t.deleted_at is None and (t.title.startswith("Chat with ") or t.title == "New conversation")


def clean(raw: str) -> str:
    """The model's answer as a sidebar title: one line, no quotes or labels, ≤ MAX_CHARS."""
    text = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S | re.I)
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    line = re.sub(r"^(title|conversation title)\s*:\s*", "", line, flags=re.I)
    line = line.strip(" *#`\"'“”‘’").rstrip(" .!?:;")
    line = re.sub(r"\s+", " ", line)
    return _shorten(line)


def fallback(first_user: str) -> str:
    """Your first message, cut to fit, for when no model could name the chat."""
    text = re.sub(r"\s+", " ", first_user or "").strip()
    return _shorten(text) or "Chat"


def _shorten(text: str) -> str:
    if len(text) <= MAX_CHARS:
        return text
    cut = text[:MAX_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or text[:MAX_CHARS]) + "…"


def _opening(thread_id: str) -> tuple[str, str]:
    """The first thing you said and the agent's first reply."""
    with db.session() as s:
        msgs = s.exec(select(Message).where(Message.thread_id == thread_id,
                                            Message.role.in_([Role.user, Role.agent]))
                      .order_by(Message.created_at).limit(6)).all()
    user = next((m.content for m in msgs if m.role == Role.user and m.content.strip()), "")
    agent = next((m.content for m in msgs if m.role == Role.agent and m.content.strip()), "")
    return user, agent


def _asked_so_far(thread_id: str) -> list[str]:
    """What you've said in the chat so far, oldest first: the request may come after a hello."""
    with db.session() as s:
        msgs = s.exec(select(Message).where(Message.thread_id == thread_id, Message.role == Role.user)
                      .order_by(Message.created_at.desc()).limit(4)).all()
    return [m.content.strip() for m in reversed(msgs) if m.content.strip()]


async def _ask_model(agent: AgentDef, user: str, reply: str, thread_id: str | None = None,
                     early: bool = False) -> str:
    from pydantic_ai import Agent

    from .context import get_settings
    from .llm import build_agent_model, build_model_for

    cfg = get_settings()
    from .thinking import own_model_settings

    if cfg.get("model"):
        model, settings = build_model_for(cfg.get("provider_id"), cfg["model"], "the summary model"), None
    else:
        model, settings = build_agent_model(agent), await own_model_settings(agent)
    namer = Agent(model, instructions=EARLY_RULES if early else RULES, name=f"{agent.name} (naming the chat)",
                  model_settings=settings)
    prompt = f"The user said:\n{user[:1500]}"
    if reply:
        prompt += f"\n\n{agent.name} replied:\n{reply[:1500]}"
    # conversation_id: its spans belong to the chat's session in Phoenix, like the turn's.
    result = await asyncio.wait_for(namer.run(prompt, conversation_id=thread_id), timeout=90)
    return clean(str(result.output))


def _is_none(title: str) -> bool:
    return title.strip().upper().rstrip(".") in (NONE, "N/A", "NO TITLE")


async def title_thread(thread_id: str, broker=None, early: bool = False) -> str | None:
    """Name the chat if it still has its default name. Returns the new title, if any.

    early: the turn has just started, so name it from what you've asked alone, and leave
    the default name if that's only a greeting (the next turn tries again).
    """
    if thread_id in _naming:
        return None
    _naming.add(thread_id)
    try:
        return await _title_thread(thread_id, broker, early)
    finally:
        _naming.discard(thread_id)


async def _title_thread(thread_id: str, broker, early: bool) -> str | None:
    with db.session() as s:
        t = s.get(Thread, thread_id)
        agent = s.get(AgentDef, t.agent_id) if t else None
    if t is None or agent is None or not needs_title(t):
        return None
    if early:
        said = _asked_so_far(thread_id)
        user, reply, latest = "\n\n".join(said), "", (said[-1] if said else "")
    else:
        user, reply = _opening(thread_id)
        latest = user
    if not user:
        return None
    try:
        title = await _ask_model(agent, user, reply, thread_id, early=early)
    except Exception as e:  # noqa: BLE001  (a title is never worth failing over)
        log.warning("couldn't name chat %s with a model: %s", thread_id, e)
        title = ""
    if early and _is_none(title):
        return None  # nothing to work on yet: keep the default name for now
    if not title:
        if early and len(latest.split()) < MIN_FALLBACK_WORDS:
            return None  # "hi" isn't a name; the next turn tries again
        title = fallback(latest)
    with db.session() as s:
        t = s.get(Thread, thread_id)
        if t is None or not needs_title(t):  # renamed or deleted meanwhile
            return None
        t.title = title
        s.add(t)
        s.commit()
        s.refresh(t)
        data = json.loads(t.model_dump_json())
    if broker is not None:
        await broker.publish(thread_id, "thread_updated", thread=data)
    return title


def title_soon(thread_id: str, broker=None, early: bool = False) -> None:
    """Name the chat in the background (the turn that triggered it doesn't wait)."""
    task = asyncio.create_task(title_thread(thread_id, broker, early))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def reset_channel_titles() -> int:
    """Chats a chat channel started used to be called "<channel>: <agent>", which isn't a
    name this module replaces. Give them back the default name so they're named like any
    other chat. Returns how many."""
    from .models import NotificationChannel

    with db.session() as s:
        channels = {c.name for c in s.exec(select(NotificationChannel)).all()}
        if not channels:
            return 0
        agents = {a.id: a.name for a in s.exec(select(AgentDef)).all()}
        n = 0
        for t in s.exec(select(Thread).where(Thread.deleted_at.is_(None))).all():
            agent = agents.get(t.agent_id)
            if agent and t.title in {f"{c}: {agent}" for c in channels}:
                t.title = default_title(agent)
                s.add(t)
                n += 1
        s.commit()
    return n


async def backfill(broker=None, delay: float = 20) -> None:
    """Once at start-up: name chats from before titles existed (one at a time)."""
    await asyncio.sleep(delay)
    try:
        reset_channel_titles()
    except Exception:  # noqa: BLE001
        log.exception("couldn't reset the names of chats started from chat channels")
    with db.session() as s:
        ids = [t.id for t in s.exec(select(Thread).where(Thread.deleted_at.is_(None))
                                    .order_by(Thread.created_at.desc())).all() if needs_title(t)]
    for tid in ids:
        try:
            await title_thread(tid, broker)
        except Exception:  # noqa: BLE001
            log.exception("naming chat %s failed", tid)
