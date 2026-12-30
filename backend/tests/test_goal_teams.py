"""Self-forming teams on standing goals: an agent with a team size above 1 hands startable
next actions to team members that work them in parallel: its existing agents
(delegate_action) and sub-agents (assign_action). Dependencies between actions, team slots,
results landing on actions (no report turns), a failed result blocking its action for the
lead, the runner waiting on the team only when the lead has nothing to do, the done check,
approval mode, Stop, and one action per agent per goal."""

from __future__ import annotations

import asyncio
import re
import time

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from app import db, workitems as wi
from app.models import Job, JobKind, WorkItem, WorkStatus

from .conftest import SCRIPTS, _last_prompt, _tool_returns

TEAM: dict = {"fail": set(), "tasks": [], "delay": 1.0, "tools": [], "roles": {}, "assigned": [],
              "agents": [], "hold": None}


def _returns(messages) -> dict:
    out = {}
    for r in reversed(_tool_returns(messages)):
        out.setdefault(r.tool_name, []).append(r.content)
    return out


def _last(messages):
    rs = _tool_returns(messages)
    return (rs[0].tool_name, rs[0].content) if rs else (None, None)


async def team_lead(messages, info):
    """As a goal's lead: plans A and B (parallel) and C (after both), hands A and B to its
    team, then does C itself and claims done. A blocked action gets dropped. As a team
    member (the same model): does its action, or fails the ones listed in TEAM["fail"]."""
    prompt = _last_prompt(messages)
    if prompt.startswith("You're on"):
        TEAM["tasks"].append(prompt)
        if TEAM["hold"] is not None:  # a test that looks at the team at work lets it finish
            await asyncio.wait_for(TEAM["hold"].wait(), 60)
        else:
            await asyncio.sleep(TEAM["delay"])
        action = re.search(r"^Your action: (.+)$", prompt, re.M).group(1)
        out = info.output_tools[0].name
        if action in TEAM["fail"]:
            return ModelResponse(parts=[ToolCallPart(out, {"status": "failed",
                                                           "summary": f"couldn't reach the switch for {action}"})])
        return ModelResponse(parts=[ToolCallPart(out, {"status": "done", "summary": f"found 3 VLANs for {action}",
                                                       "details": "10, 20, 30"})])
    if not prompt.startswith("[Goal turn"):
        return ModelResponse(parts=[TextPart("ok")])
    if info.function_tools:
        TEAM["tools"].append(sorted(t.name for t in info.function_tools))
    name, content = _last(messages)
    got = _returns(messages)
    if "(none yet" in prompt:
        if name is None:
            return ModelResponse(parts=[ToolCallPart("add_action", {"title": "Audit core switch"})])
        adds = got.get("add_action", [])
        if name == "add_action" and len(adds) == 1:
            return ModelResponse(parts=[ToolCallPart("add_action", {"title": "Audit edge switch"})])
        if name == "add_action" and len(adds) == 2:
            return ModelResponse(parts=[ToolCallPart("add_action", {
                "title": "Write the VLAN notes", "after": [adds[0]["action_id"], adds[1]["action_id"]]})])
        why = "No agent of mine audits switches; this is a one-off for this goal."
        if name == "add_action" and len(adds) == 3:
            return ModelResponse(parts=[ToolCallPart("assign_action", {
                "action_id": adds[0]["action_id"], "role": TEAM["roles"].get("core", "Core auditor"),
                "why_not_existing_agents": why, "instructions": "Use SNMP."})])
        if name == "assign_action" and len(got["assign_action"]) == 1:
            TEAM["assigned"].append(content)
            return ModelResponse(parts=[ToolCallPart("assign_action", {
                "action_id": adds[1]["action_id"], "role": TEAM["roles"].get("edge", "Edge auditor"),
                "why_not_existing_agents": why})])
        if name == "assign_action":
            TEAM["assigned"].append(content)
        return ModelResponse(parts=[TextPart(f"Team at work: {content}")])
    # Later turns: drop a blocked action, else start the next to-do, finish it, claim done.
    blocked = re.search(r"^- \[blocked[^\]]*\] (\w+):", prompt, re.M)
    todo = [m for m in re.finditer(r"^- \[to do([^\]]*)\] (\w+):", prompt, re.M) if "waiting for" not in m.group(1)]
    mine = re.search(r"^- \[in progress\] (\w+):", prompt, re.M)
    if name is None:
        if blocked:
            return ModelResponse(parts=[ToolCallPart("drop_action", {"action_id": blocked.group(1),
                                                                     "reason": "the other audit covers it"})])
        if mine:
            return ModelResponse(parts=[ToolCallPart("complete_action", {"action_id": mine.group(1), "result": "notes written"})])
        if todo:
            return ModelResponse(parts=[ToolCallPart("start_action", {"action_id": todo[0].group(2)})])
        return ModelResponse(parts=[ToolCallPart("claim_done", {"evidence": "Audits done and notes written."})])
    if name == "drop_action":
        return ModelResponse(parts=[TextPart("Dropped it; carrying on next turn.")])
    if name == "start_action":
        aid = todo[0].group(2) if todo else None
        return ModelResponse(parts=[ToolCallPart("complete_action", {"action_id": aid, "result": "notes written"})])
    if name == "complete_action":
        return ModelResponse(parts=[ToolCallPart("claim_done", {"evidence": "Audits done and notes written."})])
    return ModelResponse(parts=[TextPart(f"Status: {content}")])


SCRIPTS["team-lead"] = team_lead


async def agent_lead(messages, info):
    """Like team_lead, but hands the two audits to existing agents with delegate_action
    (names in TEAM["agents"]). As a team member it answers the same way."""
    prompt = _last_prompt(messages)
    if prompt.startswith("You're on") or not prompt.startswith("[Goal turn") or "(none yet" not in prompt:
        return await team_lead(messages, info)
    if info.function_tools:
        TEAM["tools"].append(sorted(t.name for t in info.function_tools))
    name, content = _last(messages)
    got = _returns(messages)
    adds = got.get("add_action", [])
    if name is None:
        return ModelResponse(parts=[ToolCallPart("add_action", {"title": "Audit core switch"})])
    if name == "add_action" and len(adds) == 1:
        return ModelResponse(parts=[ToolCallPart("add_action", {"title": "Audit edge switch"})])
    if name == "add_action" and len(adds) == 2:
        return ModelResponse(parts=[ToolCallPart("add_action", {
            "title": "Write the VLAN notes", "after": [adds[0]["action_id"], adds[1]["action_id"]]})])
    core_to, edge_to = TEAM["agents"]
    if name == "add_action" and len(adds) == 3:
        return ModelResponse(parts=[ToolCallPart("delegate_action", {
            "action_id": adds[0]["action_id"], "agent_name": core_to, "instructions": "Use SNMP."})])
    if name == "delegate_action" and len(got["delegate_action"]) == 1:
        TEAM["assigned"].append(content)
        return ModelResponse(parts=[ToolCallPart("delegate_action", {
            "action_id": adds[1]["action_id"], "agent_name": edge_to})])
    if name == "delegate_action":
        TEAM["assigned"].append(content)
    return ModelResponse(parts=[TextPart(f"Team at work: {content}")])


SCRIPTS["agent-lead"] = agent_lead

LIMITS = {"concurrent": 3, "per_task": 3, "per_day": 20, "max_minutes": 5, "max_requests": 10}


async def _lead(hq, **kw) -> dict:
    body = {"name": "Mainframe", "model": "fake:team-lead", "subagent_mode": "allowed",
            "subagent_limits": LIMITS, "goal_team_size": 3, **kw}
    return await hq.agent(**body)


async def _goal(hq, agent_id: str) -> dict:
    r = await hq.http.post("/api/work-items", json={
        "title": "Document the VLANs", "agent_id": agent_id, "objective": "Know every VLAN.",
        "done_criteria": "A note per VLAN.", "status": "ready"})
    assert r.status_code == 201, r.text
    return r.json()


def _g(goal_id: str) -> WorkItem:
    return wi.get(goal_id)


def _acts(goal_id: str) -> dict[str, WorkItem]:
    return {a.title: a for a in wi.actions(goal_id)}


async def run_until(hq, pred, timeout: float = 25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await wi.tick(hq.runtime)
        if pred():
            return
        await asyncio.sleep(0.1)
    g = [(x.title, x.status, x.waiting_on) for x in _all_goals()]
    acts = [(a.title, a.status, a.job_id, a.result) for x in _all_goals() for a in wi.actions(x.id)]
    raise AssertionError(f"timed out; goals={g} actions={acts}")


def _all_goals():
    from sqlmodel import select
    with db.session() as s:
        return list(s.exec(select(WorkItem).where(WorkItem.kind == "goal")).all())


def _reset():
    TEAM.update(fail=set(), tasks=[], delay=1.0, tools=[], roles={}, assigned=[], agents=[], hold=None)


# --------------------------------------------------------------------------- the loop

async def test_team_works_parallel_actions_then_the_lead_finishes(hq):
    _reset()
    await hq.start_worker(concurrency=6)
    lead = await _lead(hq)
    g = await _goal(hq, lead["id"])
    # Both audits go to the team; the notes wait for them; the lead waits on its team.
    await run_until(hq, lambda: (_g(g["id"]).waiting_on or {}).get("kind") == "team")
    acts = _acts(g["id"])
    core, edge, notes = acts["Audit core switch"], acts["Audit edge switch"], acts["Write the VLAN notes"]
    assert notes.depends_on == [core.id, edge.id] and notes.status == WorkStatus.backlog
    assert wi.on_team(core) and wi.on_team(edge) and core.assignee_agent_id != edge.assignee_agent_id
    card = wi.card(_g(g["id"]))
    assert card["team"] == {"size": 3, "working": 2, "free_slots": 0, "agents": [], "sub_agents": True}
    by_id = {a["id"]: a for a in card["actions"]}
    assert by_id[notes.id]["waiting_for"] == [core.id, edge.id]
    assert by_id[core.id]["worked_by"].startswith("Core auditor (Mainframe #")
    # The lead got assign_action; team members got their goal and action, not the chat.
    assert "assign_action" in TEAM["tools"][0]
    assert any("Your action: Audit core switch" in t and "Know every VLAN." in t and "Use SNMP." in t
               for t in TEAM["tasks"])
    # Then the results land, the lead writes the notes itself and claims done.
    await run_until(hq, lambda: _g(g["id"]).status == WorkStatus.review)
    acts = _acts(g["id"])
    assert acts["Audit core switch"].status == WorkStatus.done
    assert acts["Audit core switch"].result.startswith("found 3 VLANs for Audit core switch")
    assert acts["Write the VLAN notes"].status == WorkStatus.done and acts["Write the VLAN notes"].assignee_agent_id is None
    log = [e.text for e in wi.events(g["id"])]
    assert any(t.startswith("Assigned to Core auditor") for t in log)
    assert any(e.actor.startswith("Edge auditor") and e.text.startswith("Done: Audit edge switch")
               for e in wi.events(g["id"]))
    # No report turns for team results: the board carries them.
    reports = [j for j in hq.jobs() if j.kind == JobKind.turn and (j.meta or {}).get("report_for")]
    assert reports == []
    # The second turn's card showed who did what.
    assert _g(g["id"]).turns >= 2
    d = (await hq.http.get(f"/api/work-items/{g['id']}")).json()
    by_title = {a["title"]: a for a in d["actions"]}
    assert by_title["Audit core switch"]["assignee"].startswith("Core auditor")
    assert by_title["Write the VLAN notes"]["after"] == [core.id, edge.id]
    assert d["team_size"] == 3 and d["team_working"] == 0


async def test_a_failed_team_result_blocks_its_action_for_the_lead(hq):
    _reset()
    TEAM["fail"] = {"Audit edge switch"}
    await hq.start_worker(concurrency=6)
    lead = await _lead(hq)
    g = await _goal(hq, lead["id"])
    await run_until(hq, lambda: _acts(g["id"]).get("Audit edge switch") is not None
                    and _acts(g["id"])["Audit edge switch"].status in (WorkStatus.blocked, WorkStatus.dropped))
    edge = _acts(g["id"])["Audit edge switch"]
    assert "couldn't reach the switch" in edge.result
    # The lead re-plans (drops it), the notes become startable, and it finishes.
    await run_until(hq, lambda: _g(g["id"]).status == WorkStatus.review)
    acts = _acts(g["id"])
    assert acts["Audit edge switch"].status == WorkStatus.dropped
    assert acts["Write the VLAN notes"].status == WorkStatus.done


# --------------------------------------------------------------------------- rules

async def test_dependencies_and_team_slots(hq):
    lead = await _lead(hq, goal_team_size=2)
    g = await _goal(hq, lead["id"])
    wi.pull(lead["id"])
    a = wi.new_action(g["id"], "First", actor="x")
    b = wi.new_action(g["id"], "Second", actor="x")
    c = wi.new_action(g["id"], "Third", actor="x", after=[a.id])
    try:
        wi.new_action(g["id"], "Bad", actor="x", after=["nope"])
        raise AssertionError("unknown dependency accepted")
    except wi.WorkError as e:
        assert "no action nope" in str(e)
    try:
        wi.set_action(g["id"], c.id, WorkStatus.in_progress, actor="x")
        raise AssertionError("started before its dependency")
    except wi.WorkError as e:
        assert "comes after 'First'" in str(e)
    # Team size 2 = the lead plus one sub-agent.
    wi.reserve_for_team(g["id"], a.id, actor="x")
    try:
        wi.reserve_for_team(g["id"], b.id, actor="x")
        raise AssertionError("team over its size")
    except wi.WorkError as e:
        assert "team is full" in str(e)
    # The lead still works one of its own alongside the team.
    wi.set_action(g["id"], b.id, WorkStatus.in_progress, actor="x")
    try:
        wi.set_action(g["id"], a.id, WorkStatus.done, actor="x")
        raise AssertionError("the lead finished its team's action")
    except wi.WorkError as e:
        assert "team member is working" in str(e)
    # A reservation that couldn't become a sub-agent is released.
    wi.release_team(g["id"], a.id)
    assert _acts(g["id"])["First"].status == WorkStatus.backlog and not _acts(g["id"])["First"].job_id



async def test_lead_can_hand_over_an_action_it_started(hq):
    lead = await _lead(hq, goal_team_size=2)
    g = await _goal(hq, lead["id"])
    wi.pull(lead["id"])
    a = wi.new_action(g["id"], "Research engines", actor="x")
    b = wi.new_action(g["id"], "Inspect lab", actor="x")
    wi.set_action(g["id"], a.id, WorkStatus.in_progress, actor="x")
    got = wi.reserve_for_team(g["id"], a.id, actor="x")
    assert got.status == WorkStatus.in_progress and got.job_id == wi.PENDING
    assert any(e.text.startswith("Handed over") for e in wi.events(g["id"]))
    # The lead is free to start another one of its own.
    wi.set_action(g["id"], b.id, WorkStatus.in_progress, actor="x")
    # An action a team member is already on can't be handed over again.
    try:
        wi.reserve_for_team(g["id"], a.id, actor="x")
        raise AssertionError("re-assigned a team member's action")
    except wi.WorkError as e:
        assert "only to-do actions" in str(e)

async def test_no_team_without_sub_agents(hq):
    agent = await hq.agent(name="Solo", model="fake:team-lead", goal_team_size=3)  # sub-agents off
    from app.runtime import load_agent
    assert wi.team_size(load_agent(agent["id"])) == 1
    g = await _goal(hq, agent["id"])
    wi.pull(agent["id"])
    a = wi.new_action(g["id"], "First", actor="x")
    try:
        wi.reserve_for_team(g["id"], a.id, actor="x")
        raise AssertionError("assigned without a team")
    except wi.WorkError as e:
        assert "no team" in str(e)
    lanes = (await hq.http.get("/api/board")).json()
    assert next(x for x in lanes["goals"] if x["id"] == g["id"])["team_size"] == 1


async def test_team_size_is_capped_by_the_sub_agent_limit(hq):
    from app.runtime import load_agent

    lead = await _lead(hq, goal_team_size=5, subagent_limits={**LIMITS, "concurrent": 2})
    assert wi.team_size(load_agent(lead["id"])) == 3  # itself + 2 at once
    ask = await _lead(hq, name="Asker", goal_team_size=5, subagent_mode="ask",
                      subagent_limits={**LIMITS, "concurrent": 1})
    assert wi.team_size(load_agent(ask["id"])) == 5  # your grant decides in ask mode


async def test_ask_mode_needs_your_ok_and_releases_the_action(hq):
    """In "Ask me first" mode, assign_action is refused until you approve a staffing request;
    the action isn't left reserved, and the lead does the work itself instead."""
    _reset()
    await hq.start_worker(concurrency=4)
    lead = await _lead(hq, subagent_mode="ask")
    g = await _goal(hq, lead["id"])
    await run_until(hq, lambda: _g(g["id"]).status == WorkStatus.review)
    acts = _acts(g["id"])
    assert not [j for j in hq.jobs() if (j.meta or {}).get("goal_action")]
    assert all(a.assignee_agent_id is None for a in acts.values())
    assert not any(e.text.startswith("Assigned to") for e in wi.events(g["id"]))
    assert acts["Audit core switch"].status == WorkStatus.done  # the lead did it itself


async def test_claim_done_waits_for_the_team(hq):
    from types import SimpleNamespace

    lead = await _lead(hq)
    g = await _goal(hq, lead["id"])
    wi.pull(lead["id"])
    a = wi.new_action(g["id"], "First", actor="x")
    wi.reserve_for_team(g["id"], a.id, actor="x")
    ts = wi.goal_toolset(hq.runtime, team=True)
    claim = ts.tools["claim_done"].function
    ctx = SimpleNamespace(deps=SimpleNamespace(agent_id=lead["id"], thread_id=_g(g["id"]).thread_id, depth=0))
    out = await claim(ctx, "all done")
    assert "team is still working" in out["error"]
    assert "assign_action" in ts.tools and "assign_action" not in wi.goal_toolset(hq.runtime).tools


async def test_stop_puts_team_actions_back_to_do(hq):
    _reset()
    TEAM["delay"] = 30
    await hq.start_worker(concurrency=6)
    lead = await _lead(hq)
    g = await _goal(hq, lead["id"])
    await run_until(hq, lambda: sum(1 for a in wi.actions(g["id"]) if wi.on_team(a)) == 2
                    and all(a.job_id != wi.PENDING for a in wi.actions(g["id"])))
    r = await hq.http.post(f"/api/threads/{_g(g['id']).thread_id}/stop")
    assert r.status_code == 200
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and any(wi.on_team(a) for a in wi.actions(g["id"])):
        await asyncio.sleep(0.1)
    acts = _acts(g["id"])
    assert acts["Audit core switch"].status == WorkStatus.backlog and not acts["Audit core switch"].job_id
    assert _g(g["id"]).status == WorkStatus.blocked
    assert any(t.startswith("Stopped: Audit") for t in (e.text for e in wi.events(g["id"])))
    with db.session() as s:
        from sqlmodel import select
        team_jobs = s.exec(select(Job).where(Job.origin_thread_id == _g(g["id"]).thread_id)).all()
    assert all(j.status.value in ("done", "failed") for j in team_jobs)


# --------------------------------------------------------------------------- duplicates

async def test_a_team_member_that_duplicates_an_agent_is_refused(hq, monkeypatch):
    """The sub-agent duplicate check applies to team assignments: by name, and by
    description. The comparison sees the work itself (role, action, instructions), not the
    goal and team context in the briefing, which would water it down."""
    from app import subagents

    _reset()
    TEAM["roles"] = {"core": "Breaker helper"}  # names an existing agent
    seen: list[str] = []

    async def fake_embed(texts, is_query):
        # "Switch work" matches Breaker's description, unless it's buried in a long text.
        if is_query:
            seen.extend(texts)
        return [[1.0, 0.0] if "switch" in x.lower() and len(x) < 300 else [0.0, 1.0] for x in texts]

    monkeypatch.setattr(subagents, "_embed", fake_embed)
    await hq.start_worker(concurrency=4)
    await hq.agent(name="Breaker", description="Monitors the network switches", model="fake:worker")
    lead = await _lead(hq)
    g = await _goal(hq, lead["id"])
    await run_until(hq, lambda: _g(g["id"]).status == WorkStatus.review)
    core_refusal, edge_refusal = TEAM["assigned"][:2]
    assert core_refusal["status"] == "refused" and "would duplicate Breaker" in core_refusal["summary"]
    assert edge_refusal["status"] == "refused" and "would duplicate Breaker" in edge_refusal["summary"]
    # It compared the work, not the briefing.
    edge_query = next(t for t in seen if t.startswith("Edge auditor:"))
    assert edge_query == "Edge auditor: Audit edge switch" and "Know every VLAN" not in edge_query
    # Nothing was handed to a sub-agent, nothing was left reserved; the lead did the work.
    assert not [j for j in hq.jobs() if (j.meta or {}).get("goal_action")]
    acts = _acts(g["id"])
    assert all(a.assignee_agent_id is None for a in acts.values())
    assert acts["Audit core switch"].status == WorkStatus.done


async def test_the_lead_says_why_no_existing_agent_will_do(hq):
    from types import SimpleNamespace

    lead = await _lead(hq)
    g = await _goal(hq, lead["id"])
    wi.pull(lead["id"])
    a = wi.new_action(g["id"], "First", actor="x")
    assign = wi.goal_toolset(hq.runtime, team=True).tools["assign_action"].function
    ctx = SimpleNamespace(deps=SimpleNamespace(agent_id=lead["id"], thread_id=_g(g["id"]).thread_id, depth=0))
    out = await assign(ctx, a.id, "Helper", "dunno")
    assert out["status"] == "refused" and "why none of the existing agents" in out["summary"]
    assert _acts(g["id"])["First"].status == WorkStatus.backlog and not _acts(g["id"])["First"].job_id


# --------------------------------------------------------------------------- existing agents

async def _crew(hq) -> tuple[dict, dict]:
    breaker = await hq.agent(name="Breaker", description="Network switches and routers",
                             model="fake:team-lead", pronouns="he/him")
    lifeline = await hq.agent(name="Lifeline", description="Monitoring and alerts",
                              model="fake:team-lead")
    return breaker, lifeline


async def test_existing_agents_work_actions_in_parallel(hq):
    """A lead with agents to delegate to and no sub-agents still forms a team: it hands
    actions to its own agents with delegate_action, keeps working, and their results land on
    the actions (no report turns), shown as its agents rather than sub-agents."""
    _reset()
    await hq.start_worker(concurrency=6)
    breaker, lifeline = await _crew(hq)
    TEAM["agents"] = ["Breaker", "Lifeline"]
    # The members wait until the checks below are done. With a fixed delay, a slow runner
    # could let a member finish before the lead had handed out the second action.
    TEAM["hold"] = asyncio.Event()
    lead = await hq.agent(name="Mainframe", model="fake:agent-lead", goal_team_size=3,
                          delegates=[breaker["id"], lifeline["id"]])
    from app.runtime import load_agent
    assert wi.team_size(load_agent(lead["id"])) == 3
    g = await _goal(hq, lead["id"])
    await run_until(hq, lambda: (_g(g["id"]).waiting_on or {}).get("kind") == "team")
    acts = _acts(g["id"])
    core, edge = acts["Audit core switch"], acts["Audit edge switch"]
    assert wi.on_team(core) and wi.on_team(edge)
    assert (core.assignee_agent_id, edge.assignee_agent_id) == (breaker["id"], lifeline["id"])
    # The lead got delegate_action, not assign_action (it can't create sub-agents).
    assert "delegate_action" in TEAM["tools"][0] and "assign_action" not in TEAM["tools"][0]
    assert all(c["ok"] for c in TEAM["assigned"][:2])
    card = wi.card(_g(g["id"]))
    assert card["team"] == {"size": 3, "working": 2, "free_slots": 0,
                            "agents": ["Breaker", "Lifeline"], "sub_agents": False}
    by_id = {a["id"]: a for a in card["actions"]}
    assert by_id[core.id]["worked_by"] == "Breaker" and by_id[core.id]["member"] == "agent"
    assert "Breaker (your agent)" in wi.card_prompt(_g(g["id"]))
    assert "delegate_action" in wi.card_prompt(_g(g["id"])) and "assign_action" not in wi.card_prompt(_g(g["id"]))
    # Breaker got the goal, its action and the lead's instructions, as a delegated task.
    jobs = [j for j in hq.jobs() if (j.meta or {}).get("goal_action")]
    assert {j.assignee_agent_id for j in jobs} == {breaker["id"], lifeline["id"]}
    assert all(j.kind == JobKind.task and j.background and j.requester_agent_id == lead["id"] for j in jobs)
    core_job = next(j for j in jobs if j.assignee_agent_id == breaker["id"])
    assert "Your action: Audit core switch" in core_job.task and "Use SNMP." in core_job.task
    # The goal's huddle shows the hand-over as the lead's message to Breaker, who joined it;
    # no delegation card.
    thread_id = _g(g["id"]).thread_id
    said = hq.messages(thread_id)
    handoffs = [m for m in said if (m.meta or {}).get("kind") == "goal_handoff"]
    assert any(m.content == "@Breaker Audit core switch\n\nUse SNMP." and m.agent_id == lead["id"]
               for m in handoffs)
    assert not [m for m in said if (m.meta or {}).get("kind") == "delegation_result"]
    assert any(m.content == "Breaker joined the huddle." for m in said)
    # Results land, the lead finishes the notes and claims done; no report turns.
    TEAM["hold"].set()
    await run_until(hq, lambda: _g(g["id"]).status == WorkStatus.review)
    acts = _acts(g["id"])
    assert acts["Audit core switch"].status == WorkStatus.done
    assert acts["Audit core switch"].result.startswith("found 3 VLANs for Audit core switch")
    assert acts["Write the VLAN notes"].status == WorkStatus.done
    assert any(e.actor == "Lifeline" and e.text.startswith("Done: Audit edge switch")
               for e in wi.events(g["id"]))
    assert any(e.text == "Assigned to Breaker: Audit core switch" for e in wi.events(g["id"]))
    reports = [j for j in hq.jobs() if j.kind == JobKind.turn and (j.meta or {}).get("report_for")]
    assert reports == []
    # Each member posted its result in the huddle under its own name, to the lead.
    findings = [m for m in hq.messages(thread_id) if (m.meta or {}).get("kind") == "huddle_finding"]
    assert {m.agent_id for m in findings} == {breaker["id"], lifeline["id"]}
    assert all(m.content.startswith("@Mainframe found 3 VLANs") for m in findings)
    assert not [m for m in hq.messages(thread_id) if (m.meta or {}).get("kind") == "delegation_result"]
    d = (await hq.http.get(f"/api/work-items/{g['id']}")).json()
    by_title = {a["title"]: a for a in d["actions"]}
    assert by_title["Audit core switch"]["assignee"] == "Breaker"
    assert by_title["Audit core switch"]["assignee_kind"] == "agent"
    assert d["team_agents"] == ["Breaker", "Lifeline"] and d["team_sub_agents"] is False


async def test_delegate_action_rules(hq):
    """Only your own agents, one action each per goal, and a refusal leaves nothing reserved."""
    from types import SimpleNamespace

    breaker, lifeline = await _crew(hq)
    await hq.agent(name="Stranger", model="fake:worker")
    lead = await hq.agent(name="Mainframe", model="fake:agent-lead", goal_team_size=3,
                          delegates=[breaker["id"], lifeline["id"]])
    g = await _goal(hq, lead["id"])
    wi.pull(lead["id"])
    a = wi.new_action(g["id"], "First", actor="x")
    b = wi.new_action(g["id"], "Second", actor="x")
    c = wi.new_action(g["id"], "Third", actor="x", after=[a.id])
    ts = wi.goal_toolset(hq.runtime, team=True, sub_agents=False, agents=True)
    assert "delegate_action" in ts.tools and "assign_action" not in ts.tools
    hand = ts.tools["delegate_action"].function
    ctx = SimpleNamespace(deps=SimpleNamespace(agent_id=lead["id"], thread_id=_g(g["id"]).thread_id,
                                               depth=0, chain=[lead["id"]], job_id=None))
    out = await hand(ctx, a.id, "Stranger")
    assert out["status"] == "refused" and "isn't one of your agents" in out["summary"]
    assert "Breaker, Lifeline" in out["summary"]
    out = await hand(ctx, c.id, "Breaker")
    assert out["status"] == "refused" and "comes after 'First'" in out["summary"]
    out = await hand(ctx, a.id, "breaker")  # names match case-insensitively
    assert out["ok"] and out["agent"] == "Breaker"
    out = await hand(ctx, b.id, "Breaker")
    assert out["status"] == "refused" and "Breaker is already working on 'First'" in out["summary"]
    second = _acts(g["id"])["Second"]
    assert second.status == WorkStatus.backlog and not second.job_id and second.assignee_agent_id is None
    out = await hand(ctx, b.id, "Lifeline")
    assert out["ok"]
    # The lead can't take over its team's action, and claim_done waits for them.
    try:
        wi.set_action(g["id"], a.id, WorkStatus.done, actor="x")
        raise AssertionError("the lead finished its team's action")
    except wi.WorkError as e:
        assert "team member is working" in str(e)
    out = await ts.tools["claim_done"].function(ctx, "all done")
    assert "team is still working" in out["error"]


async def test_team_size_with_agents(hq):
    """Agents to delegate to are enough for a team, without sub-agents; and with agents on
    the team, the sub-agent "At once" limit doesn't cap its size (spawning still checks it)."""
    from app.runtime import load_agent

    breaker, _ = await _crew(hq)
    only_agents = await hq.agent(name="Lead A", model="fake:team-lead", goal_team_size=4,
                                 delegates=[breaker["id"]])
    assert wi.team_size(load_agent(only_agents["id"])) == 4
    everyone = await hq.agent(name="Lead B", model="fake:team-lead", goal_team_size=4, delegates=["*"],
                              subagent_mode="allowed", subagent_limits={**LIMITS, "concurrent": 1})
    assert wi.team_size(load_agent(everyone["id"])) == 4
    agent = load_agent(everyone["id"])
    assert {x.name for x in wi.team_agents(agent)} >= {"Breaker", "Lifeline", "Lead A"}
    # Delegates that are all disabled don't make a team.
    from app.models import AgentDef
    with db.session() as s:
        row = s.get(AgentDef, breaker["id"])
        row.enabled = False
        s.add(row)
        s.commit()
    assert wi.team_size(load_agent(only_agents["id"])) == 1


async def test_a_duplicate_sub_agent_points_to_delegate_action(hq, monkeypatch):
    """When a sub-agent would duplicate one of the lead's agents, the refusal says to hand
    the action to that agent with delegate_action."""
    from types import SimpleNamespace
    from app import subagents

    async def fake_embed(texts, is_query):
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(subagents, "_embed", fake_embed)
    breaker, _ = await _crew(hq)
    lead = await _lead(hq, delegates=[breaker["id"]])
    g = await _goal(hq, lead["id"])
    wi.pull(lead["id"])
    a = wi.new_action(g["id"], "Audit the switches", actor="x")
    assign = wi.goal_toolset(hq.runtime, team=True, agents=True).tools["assign_action"].function
    ctx = SimpleNamespace(deps=SimpleNamespace(agent_id=lead["id"], thread_id=_g(g["id"]).thread_id,
                                               depth=0, chain=[lead["id"]], job_id=None, cautious=False))
    out = await assign(ctx, a.id, "Breaker helper", "None of them has time for it today.")
    assert out["status"] == "refused" and "would duplicate Breaker" in out["summary"]
    assert "delegate_action" in out["summary"]
    assert _acts(g["id"])["Audit the switches"].status == WorkStatus.backlog


async def test_the_board_shows_team_work_in_each_members_lane(hq):
    """Duke hands Scarlett an action: a team card for it shows in Scarlett's lane (In
    progress), tied to Duke's goal, even though she takes no goals herself; a sub-agent's
    shows in Duke's lane; a finished one moves to Done."""
    from app.runtime import load_agent

    breaker, lifeline = await _crew(hq)
    lead = await hq.agent(name="Duke", model="fake:agent-lead", goal_team_size=4,
                          subagent_mode="allowed", subagent_limits=LIMITS,
                          delegates=[breaker["id"], lifeline["id"]])
    g = await _goal(hq, lead["id"])
    wi.pull(lead["id"])
    a = wi.new_action(g["id"], "Research engines", actor="x")
    b = wi.new_action(g["id"], "Inspect the lab", actor="x")
    c = wi.new_action(g["id"], "Write the notes", actor="x")
    wi.reserve_for_team(g["id"], a.id, actor="Duke", member_id=breaker["id"])
    wi.assigned(g["id"], a.id, load_agent(breaker["id"]), "job-1", actor="Duke")
    wi.reserve_for_team(g["id"], b.id, actor="Duke", member_id=lifeline["id"])
    wi.reserve_for_team(g["id"], c.id, actor="Duke")  # a sub-agent being set up
    wi.set_action(g["id"], b.id, WorkStatus.done, actor="you", result="ok")

    board = (await hq.http.get("/api/board")).json()
    cards = {t["title"]: t for t in board["team_cards"]}
    assert set(cards) == {"Research engines", "Inspect the lab", "Write the notes"}
    r = cards["Research engines"]
    assert (r["lane_agent_id"], r["status"], r["member"], r["member_kind"]) == \
        (breaker["id"], "in_progress", "Breaker", "agent")
    assert (r["goal_id"], r["goal_title"], r["lead_name"], r["starting"]) == (g["id"], g["title"], "Duke", False)
    done = cards["Inspect the lab"]
    assert (done["lane_agent_id"], done["status"]) == (lifeline["id"], "done")
    sub = cards["Write the notes"]
    assert (sub["lane_agent_id"], sub["member_kind"], sub["starting"]) == (lead["id"], "sub-agent", True)
    # Breaker takes no goals of his own but now has a lane for the work.
    assert breaker["id"] in {l["id"] for l in board["agents"]}
    # Breaker hands his back: it's in his lane (shown in Done) and in Duke's, to re-plan.
    wi.set_action(g["id"], a.id, WorkStatus.blocked, actor="you", result="couldn't reach it")
    board = (await hq.http.get("/api/board")).json()
    back = [(t["role"], t["lane_agent_id"]) for t in board["team_cards"] if t["title"] == "Research engines"]
    assert sorted(back) == sorted([("member", breaker["id"]), ("lead", lead["id"])])
    # Dropping the goal: what was finished stays in Done; nothing else is shown any more.
    r = await hq.http.post(f"/api/work-items/{g['id']}/move", json={"status": "dropped"})
    assert r.status_code == 200, r.text
    board = (await hq.http.get("/api/board")).json()
    assert [t["title"] for t in board["team_cards"]] == ["Inspect the lab"]
