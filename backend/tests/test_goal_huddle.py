"""A goal's conversation is a huddle: the lead hands out actions there, team members join,
post their results and ask what they need (ask_huddle), the lead's questions for you go
there, and agents' turns in it count toward the goal's turn limit instead of the per-message
huddle cap (seen 2026-12-04: Duke's questions and his team's work showed as delegation cards
in an ordinary chat with Duke)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app import db, huddles, workitems as wi
from app.models import Job, JobKind, Role, Thread, WorkStatus

from .test_goal_teams import _crew, _g, _goal


async def _setup(hq, **limits):
    breaker, lifeline = await _crew(hq)
    lead = await hq.agent(name="Duke", model="fake:agent-lead", goal_team_size=3,
                          delegates=[breaker["id"], lifeline["id"]])
    g = await _goal(hq, lead["id"])
    if limits:
        r = await hq.http.patch(f"/api/work-items/{g['id']}", json={"limits": limits})
        assert r.status_code == 200, r.text
    wi.pull(lead["id"])
    return lead, breaker, lifeline, _g(g["id"])


def _thread(g) -> Thread:
    with db.session() as s:
        return s.get(Thread, g.thread_id)


async def test_a_goal_conversation_is_a_huddle_its_lead_leads(hq):
    lead, _, _, g = await _setup(hq)
    t = _thread(g)
    assert t.huddle and huddles.members(t) == [lead["id"]] and huddles.lead(t) == lead["id"]
    assert wi.goal_huddle(t.id).id == g.id


async def test_an_open_goals_old_chat_becomes_its_huddle(hq):
    lead, _, _, g = await _setup(hq)
    with db.session() as s:  # a goal conversation from before goal huddles
        t = s.get(Thread, g.thread_id)
        t.huddle, t.members, t.lead_agent_id = False, None, None
        s.add(t)
        s.commit()
    await hq.runtime.save_message(g.thread_id, Role.agent, "Earlier work.", agent_id=lead["id"])
    await wi.tick(hq.runtime)
    t = _thread(g)
    assert t.huddle and huddles.lead(t) == lead["id"] and t.id == g.thread_id
    assert any(m.content == "Earlier work." for m in hq.messages(t.id))  # history kept


async def _member_task(hq, g, lead, member) -> Job:
    a = wi.new_action(g.id, "Research engines", actor="x")
    huddles.add_member(g.thread_id, member["id"])
    job = Job(kind=JobKind.task, origin_thread_id=g.thread_id, requester_agent_id=lead["id"],
              assignee_agent_id=member["id"], task="research", background=True, depth=1,
              chain=[lead["id"], member["id"]], pool="default",
              meta={"goal_action": a.id, "goal_id": g.id, "huddle": True, "goal_huddle": True})
    with db.session() as s:
        s.add(job)
        s.commit()
        s.refresh(job)
    return job


def _ask(hq, job, member):
    tool = wi.ask_toolset(hq.runtime).tools["ask_huddle"].function
    ctx = SimpleNamespace(deps=SimpleNamespace(job_id=job.id, agent_id=member["id"]))
    return tool, ctx


async def test_a_member_asks_the_lead_and_gets_the_answer(hq, monkeypatch):
    monkeypatch.setattr(wi, "ASK_POLL_SECONDS", 0.05)
    lead, breaker, _, g = await _setup(hq)
    job = await _member_task(hq, g, lead, breaker)
    tool, ctx = _ask(hq, job, breaker)
    turns = _g(g.id).turns

    heard = {}

    async def duke_answers():
        await asyncio.sleep(0.3)
        heard["duke"] = huddles.catch_up(_thread(g), lead["id"])  # what Duke's turn is shown
        await hq.runtime.save_message(g.thread_id, Role.agent, "Yes, include vLLM.", agent_id=lead["id"])

    out, _ = await asyncio.gather(tool(ctx, "Should I include vLLM?"), duke_answers())
    assert out == {"answer": "Yes, include vLLM.", "from": "Duke"}
    said = hq.messages(g.thread_id)
    q = next(m for m in said if (m.meta or {}).get("kind") == "huddle_question")
    assert q.content == "@Duke Should I include vLLM?" and q.agent_id == breaker["id"]
    # Duke got a turn in the huddle to answer, and it counts toward the goal's turn limit.
    asked = [j for j in hq.jobs() if j.kind == JobKind.turn and (j.meta or {}).get("asked_by") == "Breaker"]
    assert len(asked) == 1 and asked[0].assignee_agent_id == lead["id"]
    assert "Should I include vLLM?" in asked[0].task
    assert _g(g.id).turns == turns + 1
    # Duke's catch-up shows the question as Breaker's; Breaker's shows it as its own.
    assert "Breaker: @Duke Should I include vLLM?" in heard["duke"]
    assert "You (a question you asked while working an action)" in huddles.catch_up(_thread(g), breaker["id"])


async def test_a_member_asks_you(hq, monkeypatch):
    monkeypatch.setattr(wi, "ASK_POLL_SECONDS", 0.05)
    lead, breaker, _, g = await _setup(hq)
    job = await _member_task(hq, g, lead, breaker)
    tool, ctx = _ask(hq, job, breaker)

    async def you_answer():
        await asyncio.sleep(0.3)
        await hq.runtime.save_message(g.thread_id, Role.user, "The 16 GB card.")

    out, _ = await asyncio.gather(tool(ctx, "Which GPU is the target?", to="user"), you_answer())
    assert out == {"answer": "The 16 GB card.", "from": "the user"}
    assert not [j for j in hq.jobs() if (j.meta or {}).get("asked_by")]  # no agent turn


async def test_asking_someone_outside_the_huddle_or_with_no_goal_is_refused(hq):
    lead, breaker, _, g = await _setup(hq)
    job = await _member_task(hq, g, lead, breaker)
    tool, ctx = _ask(hq, job, breaker)
    out = await tool(ctx, "Thoughts?", to="Lifeline")  # not in the huddle yet
    assert "isn't in the goal's huddle" in out["error"] and "Duke" in out["error"]
    plain = SimpleNamespace(deps=SimpleNamespace(job_id=None, agent_id=breaker["id"]))
    assert "aren't working a goal action" in (await tool(plain, "Hi?"))["error"]


async def test_no_answer_in_time_says_so(hq, monkeypatch):
    monkeypatch.setattr(wi, "ASK_POLL_SECONDS", 0.05)
    lead, breaker, _, g = await _setup(hq)
    job = await _member_task(hq, g, lead, breaker)
    tool, ctx = _ask(hq, job, breaker)
    monkeypatch.setattr(wi, "MINUTE", 0.2)
    out = await tool(ctx, "Anyone?", wait_minutes=1)
    assert out["status"] == "no answer"


async def test_agent_turns_in_a_goal_huddle_use_the_goals_turn_limit(hq):
    lead, breaker, lifeline, g = await _setup(hq, max_turns=3)
    huddles.add_member(g.thread_id, breaker["id"])
    huddles.add_member(g.thread_id, lifeline["id"])
    used = _g(g.id).turns
    assert wi.huddle_turns_left(g.thread_id) == 3 - used
    turn = Job(kind=JobKind.turn, origin_thread_id=g.thread_id, assignee_agent_id=lead["id"],
               task="t", meta={"root": "r1"})
    # Duke asks both: more than the per-message chat cap would allow is fine here, up to
    # what's left of the goal's turns, and each counts toward it.
    await hq.runtime._next_in_huddle(turn, "@Breaker check the core. @Lifeline check alerts.")
    queued = [j for j in hq.jobs() if (j.meta or {}).get("mentioned_by") == "Duke"]
    assert [j.assignee_agent_id for j in queued] == [breaker["id"]]  # one at a time, in order
    assert _g(g.id).turns == used + min(2, 3 - used)
    # Out of turns: nobody else is asked, and the huddle says why.
    with db.session() as s:
        row = s.get(type(g), g.id)
        row.turns = 3
        s.add(row)
        s.commit()
    turn2 = Job(kind=JobKind.turn, origin_thread_id=g.thread_id, assignee_agent_id=breaker["id"],
                task="t", meta={"root": "r2"})
    await hq.runtime._next_in_huddle(turn2, "@Duke done, over to you.")
    assert any("used its turn limit" in m.content for m in hq.messages(g.thread_id))
    assert not [j for j in hq.jobs() if (j.meta or {}).get("mentioned_by") == "Breaker"]


async def test_an_ordinary_huddle_keeps_its_per_message_cap(hq):
    a = await hq.agent(name="Alpha", model="fake:team-lead")
    assert wi.huddle_turns_left((await hq.thread(a["id"]))["id"]) is None


# --------------------------------------------------------------------------- goal work stays the goal's

async def test_work_in_a_goal_conversation_is_tagged_and_never_planned(hq):
    """Seen 2026-12-04: "restart the goal" in the goal's chat was planned as next actions and
    its delegations ran outside the board, traced as next actions instead of the goal's."""
    from app import nextactions

    lead, _, _, g = await _setup(hq)
    job = await hq.runtime.enqueue_turn(g.thread_id, "Restart the goal. My GPU is back up.")
    assert job.meta["goal_id"] == g.id
    assert nextactions.wants_plan(load_lead(lead), job, "Restart the goal. " * 20) is False
    plain = await hq.runtime.enqueue_turn((await hq.thread(lead["id"]))["id"], "hello")
    assert "goal_id" not in (plain.meta or {})


def load_lead(lead):
    from app.runtime import load_agent
    return load_agent(lead["id"])


async def test_the_lead_hands_goal_work_out_on_the_board_not_with_delegate(hq):
    lead, breaker, _, g = await _setup(hq)
    delegate = hq.runtime._delegation_toolset().tools["delegate"].function
    ctx = SimpleNamespace(deps=SimpleNamespace(thread_id=g.thread_id, agent_id=lead["id"], depth=0,
                                               chain=[lead["id"]], job_id=None, cautious=False))
    out = await delegate(ctx, "Breaker", "Verify Basalt", background=True)
    assert out["status"] == "failed" and "delegate_action" in out["summary"]
    assert not [j for j in hq.jobs() if j.kind == JobKind.task]
