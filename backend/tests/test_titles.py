"""Chats get a short title as soon as you ask for something; the sidebar shows when they last changed."""

from __future__ import annotations

from pydantic_ai import ModelResponse, TextPart

from app import db, titles
from app.models import AgentDef, Message, Role, Thread

from .conftest import SCRIPTS, worker_fn


def test_clean_makes_a_sidebar_title():
    assert titles.clean('Title: "Wedding venues near Roanoke."') == "Wedding venues near Roanoke"
    assert titles.clean("<think>hmm</think>\n\n**APRS iGate setup**\nextra") == "APRS iGate setup"
    long = titles.clean("word " * 40)
    assert len(long) <= titles.MAX_CHARS + 1 and long.endswith("…")


def test_fallback_uses_your_first_message():
    assert titles.fallback("  find me   3 venues ") == "find me 3 venues"
    assert titles.fallback("") == "Chat"


def test_only_default_names_are_replaced():
    assert titles.needs_title(Thread(agent_id="a", title="Chat with Duke"))
    assert not titles.needs_title(Thread(agent_id="a", title="Scheduled: Morning brief"))
    assert not titles.needs_title(Thread(agent_id="a", title="Events: alerts (Duke)"))


SCRIPTS["namer"] = lambda messages, info: ModelResponse(parts=[TextPart('"May 2028 wedding venues."')])
SCRIPTS["namer"].names_chats = True
SCRIPTS["title-worker"] = worker_fn
NAMER_SAW: list[str] = []


def _greeting_namer(messages, info):
    from .conftest import _instructions

    NAMER_SAW.append(_instructions(messages))
    return ModelResponse(parts=[TextPart("NONE")])


SCRIPTS["greeting-namer"] = _greeting_namer
SCRIPTS["greeting-namer"].names_chats = True


async def test_the_turn_names_the_chat_and_updates_it(hq):
    await hq.start_worker()
    a = await hq.agent(name="Scarlett", description="Does research", model="fake:title-worker")
    t = await hq.thread(a["id"])
    assert t["title"] == "Chat with Scarlett" and t["updated_at"] is None
    await hq.say(t["id"], "find wedding venues")
    await hq.wait_agent_replies(t["id"], 1)
    # The turn names the chat in the background as it starts; let that finish first, or it can
    # rename the chat after the reset below and the direct call finds it already named.
    import asyncio
    for _ in range(200):
        with db.session() as s:
            if s.get(Thread, t["id"]).title != "Chat with Scarlett":
                break
        await asyncio.sleep(0.05)
    with db.session() as s:
        assert s.get(Thread, t["id"]).title == "Test chat"  # what the fake models answer
    with db.session() as s:
        row = s.get(Thread, t["id"])
        assert row.updated_at is not None
        # The fake worker model doesn't answer like a namer, so check the naming step directly.
        row.title = "Chat with Scarlett"
        s.add(row)
        agent = s.get(AgentDef, a["id"])
        agent.model = "fake:namer"
        s.add(agent)
        s.commit()
    assert await titles.title_thread(t["id"]) == "May 2028 wedding venues"
    assert await titles.title_thread(t["id"]) is None  # named once
    listed = (await hq.http.get("/api/threads")).json()
    assert listed[0]["id"] == t["id"] and listed[0]["title"] == "May 2028 wedding venues"


async def test_a_greeting_keeps_the_default_name_until_theres_work(hq):
    a = await hq.agent(name="Duke", description="Helps", model="fake:greeting-namer")
    t = await hq.thread(a["id"])
    with db.session() as s:
        s.add(Message(thread_id=t["id"], role=Role.user, content="hi"))
        s.commit()
    NAMER_SAW.clear()
    assert await titles.title_thread(t["id"], early=True) is None  # the model said NONE
    assert NAMER_SAW and "reply with NONE" in NAMER_SAW[0]
    with db.session() as s:
        assert s.get(Thread, t["id"]).title == "Chat with Duke"


async def test_early_naming_falls_back_only_for_a_real_request(hq, monkeypatch):
    a = await hq.agent(name="Duke", description="Helps", model="fake:greeting-namer")
    t = await hq.thread(a["id"])

    async def broken(*args, **kw):
        raise RuntimeError("model down")

    monkeypatch.setattr(titles, "_ask_model", broken)
    with db.session() as s:
        s.add(Message(thread_id=t["id"], role=Role.user, content="hello there"))
        s.commit()
    assert await titles.title_thread(t["id"], early=True) is None  # too short to be a name
    with db.session() as s:
        s.add(Message(thread_id=t["id"], role=Role.user, content="build a retro Defender clone in Python"))
        s.commit()
    assert await titles.title_thread(t["id"], early=True) == "build a retro Defender clone in Python"
