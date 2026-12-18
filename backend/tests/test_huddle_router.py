"""The huddle router: a model picks who answers a message that mentions nobody
(app/huddle_router.py)."""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo
from sqlmodel import select

from app import db, huddle_router, huddles, workitems as wi
from app.models import AgentDef, Role, Thread, UsageRecord

from .conftest import SCRIPTS, _instructions, _last_prompt
from .test_goal_huddle import _setup
from .test_huddles import SEEN, _agents_replying, _crew, _thread

ANSWER = {"text": "", "delay": 0.0}
ASKED: list[str] = []


async def _router(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    assert _instructions(messages).startswith("You route messages")
    ASKED.append(_last_prompt(messages))
    text, delay = ANSWER["text"], ANSWER["delay"]
    await asyncio.sleep(delay)
    return ModelResponse(parts=[TextPart(text)])


async def _busy(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    await asyncio.sleep(1.5)
    return ModelResponse(parts=[TextPart("busy done")])


SCRIPTS.update({"h-router": _router, "h-busy": _busy})


async def _routed(hq, answer: str, delay: float = 0.0, **settings):
    """Duke (lead), Scarlett and Snake Eyes in a huddle with a router that says `answer`."""
    ASKED.clear()
    ANSWER.update(text=answer, delay=delay)
    duke, scarlett, snake, t = await _crew(hq)
    for a in (scarlett, snake):
        await hq.http.post(f"/api/threads/{t['id']}/members", json={"agent_id": a["id"]})
    r = await hq.http.put("/api/conversations/settings",
                          json={"huddle_router_model": "fake:h-router", **settings})
    assert r.status_code == 200, r.text
    r = await hq.http.put(f"/api/threads/{t['id']}/routing", json={"routing": "router"})
    assert r.status_code == 200 and r.json()["routing"] == "router", r.text
    return duke, scarlett, snake, t


def _notes(hq, tid) -> list[str]:
    return [m.content for m in hq.messages(tid) if (m.meta or {}).get("kind") == "huddle_routed"]


# --------------------------------------------------------------------------- the answer


def test_reading_the_routers_answer():
    agents = [AgentDef(id="d", name="Duke"), AgentDef(id="s", name="Snake Eyes")]
    assert huddle_router.parse("Duke | he runs the network.", agents) == ("d", "he runs the network")
    assert huddle_router.parse("**snake-eyes** | browsing", agents) == ("s", "browsing")
    assert huddle_router.parse("<think>Duke | no</think>\n\nName: @Snake Eyes", agents) == ("s", "")
    assert huddle_router.parse("UNSURE | small talk", agents) == (None, "small talk")
    with pytest.raises(ValueError):
        huddle_router.parse("I think the backups ran fine.", agents)
    with pytest.raises(ValueError):
        huddle_router.parse("", agents)


# --------------------------------------------------------------------------- who answers


async def test_the_router_picks_a_member_and_says_why(hq):
    await hq.start_worker()
    duke, scarlett, snake, t = await _routed(hq, "Scarlett | it's about the news")
    r = await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": "anything new today?"})
    assert r.status_code == 202 and r.json()["agent_id"] == scarlett["id"]
    assert await hq.wait_agent_replies(t["id"], 1) == ["scarlett here"]
    assert _notes(hq, t["id"]) == ["The router picked Scarlett: it's about the news."]
    # Your message once, then the pick, then the answer.
    kinds = [(m.meta or {}).get("kind") or str(m.role.value) for m in hq.messages(t["id"])]
    assert kinds[-3:] == ["user", "huddle_routed", "agent"] and kinds.count("user") == 1
    # It saw the members and the message, and the message only once.
    assert "- Duke (lead):" in ASKED[0] and "- Snake Eyes:" in ASKED[0]
    assert ASKED[0].count("anything new today?") == 1
    assert "A router gives each message" in SEEN["scarlett"][0]["instructions"]
    # A later pick is shown what was said before, and the request is in the usage ledger.
    await hq.say(t["id"], "tell me more")
    await hq.wait_agent_replies(t["id"], 2)
    assert "Scarlett: scarlett here" in ASKED[1]
    with db.session() as s:
        used = s.exec(select(UsageRecord).where(UsageRecord.model == "fake:h-router")).all()
    assert len(used) == 2 and {u.agent_id for u in used} == {duke["id"]}


async def test_mentions_and_at_huddle_skip_the_router(hq):
    await hq.start_worker()
    duke, scarlett, snake, t = await _routed(hq, "Duke | no")
    await hq.say(t["id"], "@Snake Eyes check the page")
    assert await hq.wait_agent_replies(t["id"], 1) == ["snake here"]
    await hq.say(t["id"], "@huddle thoughts?")
    await hq.wait_agent_replies(t["id"], 4)
    assert ASKED == [] and _notes(hq, t["id"]) == []
    assert len([m for m in hq.messages(t["id"]) if m.role == Role.user]) == 2


@pytest.mark.parametrize("answer, delay, says", [
    ("UNSURE | small talk", 0, "wasn't sure"),
    ("Nobody in particular", 0, "couldn't pick"),
    ("Scarlett | too late", 5, "longer than 2 seconds"),
])
async def test_the_lead_answers_when_there_is_no_pick(hq, answer, delay, says):
    await hq.start_worker()
    duke, _, _, t = await _routed(hq, answer, delay, huddle_router_seconds=2)
    await hq.say(t["id"], "hello all")
    assert await hq.wait_agent_replies(t["id"], 1) == ["duke here"]
    assert len(_notes(hq, t["id"])) == 1 and says in _notes(hq, t["id"])[0]


async def test_a_broken_router_model_never_loses_a_message(hq):
    await hq.start_worker()
    _, _, _, t = await _routed(hq, "", huddle_router_model="fake:broken")
    await hq.say(t["id"], "hello all")
    assert await hq.wait_agent_replies(t["id"], 1) == ["duke here"]
    assert "couldn't pick" in _notes(hq, t["id"])[0]


async def test_the_lead_answers_without_the_router_by_default(hq):
    await hq.start_worker()
    duke, _, _, t = await _routed(hq, "Scarlett | no")
    r = await hq.http.put(f"/api/threads/{t['id']}/routing", json={"routing": "lead"})
    assert r.json()["routing"] == "lead"
    await hq.say(t["id"], "hello")
    assert await hq.wait_agent_replies(t["id"], 1) == ["duke here"]
    assert ASKED == [] and "You lead it" in SEEN["duke"][0]["instructions"]
    assert Thread(agent_id="x").routing == "lead"


# --------------------------------------------------------------------------- mid-request


async def _until(check, timeout: float = 10) -> None:
    end = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < end, "timed out"
        await asyncio.sleep(0.02)


async def test_a_follow_up_goes_to_the_one_member_working(hq):
    await hq.start_worker()
    _, _, _, t = await _routed(hq, "Duke | no")
    ben = await hq.agent(name="Ben", model="fake:h-busy")
    await hq.say(t["id"], "@Ben dig into this")
    await _until(lambda: any(j.assignee_agent_id == ben["id"] and j.status == "running" for j in hq.jobs()))
    r = await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": "and check the dates"})
    assert r.json()["agent_id"] == ben["id"] and ASKED == []
    said = [m for m in hq.messages(t["id"]) if m.content == "and check the dates"]
    assert len(said) == 1 and said[0].meta["steer"]["agent"] == "Ben"
    await hq.wait_agent_replies(t["id"], 1)


async def test_messages_show_at_once_and_keep_their_order(hq):
    await hq.start_worker()
    duke, scarlett, _, t = await _routed(hq, "Scarlett | first", delay=0.6)
    first = asyncio.create_task(hq.say(t["id"], "one"))
    await _until(lambda: ASKED)
    assert [m.content for m in hq.messages(t["id"]) if m.role == Role.user] == ["one"]  # still routing
    assert not hq.jobs()
    second = asyncio.create_task(hq.say(t["id"], "@Duke two"))
    await _until(lambda: len([m for m in hq.messages(t["id"]) if m.role == Role.user]) == 2)
    await asyncio.gather(first, second)
    assert [j.assignee_agent_id for j in hq.jobs()] == [scarlett["id"], duke["id"]]
    await hq.wait_agent_replies(t["id"], 2)


async def test_stop_while_routing_stops_the_message(hq):
    duke, scarlett, _, t = await _routed(hq, "Scarlett | it", delay=0.5)  # no worker: nothing runs
    sending = asyncio.create_task(hq.say(t["id"], "never mind"))
    await _until(lambda: ASKED)
    await hq.http.post(f"/api/threads/{t['id']}/stop")
    await sending
    assert [j.error for j in hq.jobs()] == ["Stopped by you."]
    # A message sent after Stop is a new request.
    await hq.start_worker()
    await hq.say(t["id"], "actually, do it")
    await hq.wait_agent_replies(t["id"], 1)
    assert _agents_replying(hq, t["id"]) == [scarlett["id"]]


# --------------------------------------------------------------------------- the setting


async def test_where_a_router_is_allowed(hq):
    duke, scarlett, _, t = await _crew(hq)
    url = f"/api/threads/{t['id']}/routing"
    assert (await hq.http.put(url, json={"routing": "router"})).status_code == 422  # not a huddle
    await hq.http.post(f"/api/threads/{t['id']}/members", json={"agent_id": scarlett["id"]})
    assert (await hq.http.put(url, json={"routing": "dice"})).status_code == 422
    for _ in range(2):  # choosing it again says nothing more
        assert (await hq.http.put(url, json={"routing": "router"})).status_code == 200
    assert len([m for m in hq.messages(t["id"]) if (m.meta or {}).get("kind") == "huddle_routing"]) == 1
    # With one member left there's nothing to route.
    await hq.http.delete(f"/api/threads/{t['id']}/members/{scarlett['id']}")
    assert not huddles.routed(_thread(t["id"]))
    r = await hq.http.put("/api/conversations/settings", json={"huddle_router_seconds": 500})
    assert r.json()["huddle_router_seconds"] == 60


async def test_a_goals_huddle_keeps_its_lead(hq):
    lead, breaker, _, g = await _setup(hq)
    huddles.add_member(g.thread_id, breaker["id"])
    r = await hq.http.put(f"/api/threads/{g.thread_id}/routing", json={"routing": "router"})
    assert r.status_code == 422 and "goal" in r.json()["detail"]
    assert wi.goal_huddle(g.thread_id) is not None and not huddles.routed(_thread(g.thread_id))
