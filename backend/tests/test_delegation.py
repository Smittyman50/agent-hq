from __future__ import annotations

import json
import sys
from pathlib import Path

from app.models import JobKind, JobStatus, Role

DEMO_MCP = Path(__file__).parent / "demo_mcp_server.py"


async def _team(hq, boss="fake:boss", worker="fake:worker", worker_name="Alpha", worker_pool="default"):
    w = await hq.agent(name=worker_name, description="Does research", model=worker, pool=worker_pool)
    b = await hq.agent(name="Lead", description="Supervisor", model=boss, delegates=[w["id"]])
    t = await hq.thread(b["id"])
    return b, w, t


async def test_wait_delegation_relays_result_through_workers(hq):
    await hq.start_worker()
    _, w, t = await _team(hq)
    await hq.say(t["id"], "check the RSS feeds")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Report: Worker finished"]
    turn, task = hq.jobs()
    assert (turn.kind, task.kind) == (JobKind.turn, JobKind.task)
    assert task.assignee_agent_id == w["id"] and task.origin_thread_id == t["id"]
    assert task.status == JobStatus.done and task.worker == "w1"
    assert [m.role for m in hq.messages(t["id"])] == [Role.user, Role.event, Role.agent]
    # The delegation is saved with both sides, for the UI's collapsible thread.
    meta = hq.messages(t["id"])[1].meta
    assert meta["kind"] == "delegation_result" and meta["task"] == "Please handle: check the RSS feeds"
    assert (meta["requester"], meta["assignee"], meta["result"]["status"]) == ("Lead", "Alpha", "done")
    assert meta["requester_id"] and meta["depth"] == 1


async def test_delegation_longer_than_five_seconds_still_reports_back(hq):
    # Regression: redis-py 8 times out socket reads after 5 s by default, which broke the
    # supervisor's blocking wait for any delegate that took longer ("Timeout reading from ...").
    await hq.start_worker(name="m1", pools=["default"])
    await hq.start_worker(name="desk", pools=["desktop"])
    _, _, t = await _team(hq, worker="fake:slow-worker", worker_name="Snake Eyes", worker_pool="desktop")
    await hq.say(t["id"], "open CNN and read the main headline")
    assert await hq.wait_agent_replies(t["id"], 1, timeout=30) == ["Report: Worker finished"]


async def test_delegated_results_are_attributed_and_tools_announced(hq, monkeypatch):
    from app.broker import Broker

    from .conftest import SCRIPTS, _instructions, _tool_returns, boss

    seen, events = {}, []
    publish = Broker.publish

    async def recording(self, thread_id, type_, **data):
        events.append({"type": type_, **data})
        await publish(self, thread_id, type_, **data)

    monkeypatch.setattr(Broker, "publish", recording)

    def inspecting_boss(messages, info):
        returns = _tool_returns(messages)
        if returns:
            seen["result"] = returns[-1].content
            seen["rules"] = _instructions(messages)
        return boss(False)(messages, info)

    SCRIPTS["boss-inspect"] = inspecting_boss
    await hq.start_worker()
    w = await hq.agent(name="Scarlett", description="Does research", model="fake:worker", pronouns="she/her")
    b = await hq.agent(name="Lead", description="Supervisor", model="fake:boss-inspect", delegates=[w["id"]])
    t = await hq.thread(b["id"])
    await hq.say(t["id"], "check the feeds")
    await hq.wait_agent_replies(t["id"], 1)
    # The delegator is told whose report this is, and to say so.
    assert seen["result"]["from"] == "Scarlett" and seen["result"]["status"] == "done"
    assert "Scarlett's report to you, not your own work" in seen["result"]["note"]
    assert "Never present a team" in seen["rules"]
    assert "Never invent" in seen["rules"]
    # Pronouns, when set, reach the delegator in the roster and with the result.
    assert "- Scarlett: Does research (pronouns: she/her)" in seen["rules"]
    assert "Refer to Scarlett as she/her." in seen["result"]["note"]
    # Each run announces which tool servers the agent has (none here), so a missing
    # browser shows up in the activity log instead of as "I can't browse".
    tools = [e for e in events if e["type"] == "agent_tools"]
    assert {e["agent"] for e in tools} == {"Lead", "Scarlett"} and all(e["servers"] == [] for e in tools)


async def test_single_slot_worker_does_not_deadlock(hq):
    # The supervisor waits on its delegate; it must give up its slot while waiting.
    await hq.start_worker(concurrency=1)
    _, _, t = await _team(hq)
    await hq.say(t["id"], "go")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Report: Worker finished"]


async def test_agent_pinned_to_pool_runs_on_that_pool(hq):
    await hq.start_worker(name="general", pools=["default"])
    await hq.start_worker(name="desktop-host", pools=["desktop"])
    _, _, t = await _team(hq, worker_pool="desktop")
    await hq.say(t["id"], "look at the dashboard")
    await hq.wait_agent_replies(t["id"], 1)
    turn, task = hq.jobs()
    assert turn.worker == "general" and task.worker == "desktop-host" and task.pool == "desktop"


async def test_renamed_agent_needs_no_code_change(hq):
    await hq.start_worker()
    _, w, t = await _team(hq, worker_name="Original")
    w["name"] = "Renamed Scout"
    assert (await hq.http.put(f"/api/agents/{w['id']}", json=w)).status_code == 200
    await hq.say(t["id"], "go")
    await hq.wait_agent_replies(t["id"], 1)
    assert hq.jobs()[1].assignee_agent_id == w["id"]


async def test_background_job_reports_back_in_origin_thread(hq):
    await hq.start_worker()
    _, _, t = await _team(hq, boss="fake:boss-bg")
    await hq.say(t["id"], "long research task")
    replies = await hq.wait_agent_replies(t["id"], 2)
    assert replies[0].startswith("Report:") and "background" in replies[0]
    assert replies[1] == "Update for you: Worker finished"


async def test_failed_worker_is_still_reported(hq):
    await hq.start_worker()
    _, _, t = await _team(hq, worker="fake:broken")
    await hq.say(t["id"], "do it")
    [reply] = await hq.wait_agent_replies(t["id"], 1)
    assert reply.startswith("Report: Alpha hit an error")
    assert hq.jobs()[1].status == JobStatus.failed


async def test_job_survives_worker_crash(hq):
    """Worker A dies mid-task; worker B reclaims the unacked job and finishes it."""
    a = await hq.start_worker(name="A", pools=["scouts"], claim_idle_ms=60000)
    await hq.start_worker(name="main", pools=["default"])
    _, _, t = await _team(hq, worker="fake:hang-once", worker_pool="scouts")
    await hq.say(t["id"], "survive this")

    import asyncio

    from tests.conftest import HANG

    for _ in range(200):  # wait until A is inside the (hanging) model call, not just started
        jobs = hq.jobs()
        if len(jobs) == 2 and jobs[1].status == JobStatus.running and HANG["calls"] >= 1:
            break
        await asyncio.sleep(0.05)
    await a.stop(graceful=False)  # crash: no ack
    await hq.start_worker(name="B", pools=["scouts"], claim_idle_ms=300)

    assert await hq.wait_agent_replies(t["id"], 1) == ["Report: Worker finished"]
    task = hq.jobs()[1]
    assert task.worker == "B" and task.attempts == 2 and task.status == JobStatus.done


async def test_agent_without_delegates_has_no_team_and_keeps_history(hq):
    await hq.start_worker()
    b = await hq.agent(name="Solo", model="fake:boss")
    t = await hq.thread(b["id"])
    await hq.say(t["id"], "hi")
    await hq.wait_agent_replies(t["id"], 1)
    await hq.say(t["id"], "again")
    replies = await hq.wait_agent_replies(t["id"], 2)
    assert replies[0].startswith("I have no team. (turn 1")
    assert replies[1].startswith("I have no team. (turn 2")  # history came from the checkpointer


async def test_worker_uses_registered_mcp_tool(hq):
    await hq.start_worker()
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": "demo", "transport": "stdio", "command": sys.executable,
        "args": [str(DEMO_MCP)], "approval_rules": {}})).json()
    probe = await hq.http.get(f"/api/tool-servers/{srv['id']}/tools")
    assert probe.status_code == 200 and probe.json()[0]["name"] == "add"
    await hq.agent(name="Calc", description="Adds", model="fake:worker", tool_server_ids=[srv["id"]])
    b = await hq.agent(name="Boss", model="fake:boss", delegates=["*"])
    t = await hq.thread(b["id"])
    await hq.say(t["id"], "add numbers")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Report: Worker finished (tool said 5)"]


async def test_workers_are_listed(hq):
    await hq.start_worker(name="gpu-box", pools=["gpu", "default"])
    import asyncio
    # The worker registers from its heartbeat loop, so poll for it instead of sleeping a fixed time.
    workers: list = []
    for _ in range(100):
        workers = (await hq.http.get("/api/system/workers")).json()
        if workers:
            break
        await asyncio.sleep(0.1)
    assert workers, "worker gpu-box never appeared in /api/system/workers within 10s"
    assert workers[0]["name"] == "gpu-box" and workers[0]["pools"] == ["gpu", "default"]


async def test_export_import_roundtrip(hq):
    w = await hq.agent(name="W", description="worker", model="fake:worker", pool="gpu")
    b = await hq.agent(name="B", model="fake:boss", delegates=[w["id"]], is_default=True)
    await hq.http.post("/api/subscriptions", json={
        "name": "alerts", "topic_filter": "homelab/alerts/#", "agent_id": b["id"]})
    exported = (await hq.http.get("/api/agents/export")).json()
    agents = {a["name"]: a for a in exported["agents"]}
    assert agents["B"]["delegates"] == ["W"] and agents["W"]["pool"] == "gpu"
    assert exported["subscriptions"][0]["agent"] == "B"
    r = (await hq.http.post("/api/agents/import", json=exported)).json()
    assert r == {"providers": 0, "agents": 2, "tool_servers": 0, "subscriptions": 1}


async def test_example_crew_imports_as_data(hq):
    data = json.loads((Path(__file__).parents[2] / "examples" / "agents.example.json").read_text())
    await hq.http.post("/api/agents/import", json=data)
    agents = {a["name"]: a for a in (await hq.http.get("/api/agents")).json()}
    assert {agents[n]["id"] for n in ("Scarlett", "Snake Eyes")} == set(agents["Duke"]["delegates"])
    # Desktops are created in the UI, so the example doesn't point at one that isn't there:
    # that would leave Snake Eyes with dead tool servers and take the name desktop-1.
    assert agents["Snake Eyes"]["tool_server_ids"] == []
    assert len(agents["Scarlett"]["tool_server_ids"]) == 1
    assert agents["Snake Eyes"]["vision_model"] and agents["Snake Eyes"]["fallback_provider_id"]


async def test_a_plain_text_answer_from_a_delegate_is_kept(hq):
    # Regression (trace 2026-11-08): Scarlett found three articles but wrote them as a text
    # table instead of calling the result tool; the run "failed" and her work was lost.
    from pydantic_ai.messages import ModelResponse, TextPart

    from .conftest import SCRIPTS

    SCRIPTS["texter"] = lambda messages, info: ModelResponse(parts=[TextPart(
        "| # | Title |\n|---|---|\n| 1 | 5 Docker Containers You Need for a Home AI Lab |")])
    await hq.start_worker()
    _, _, t = await _team(hq, worker="fake:texter", worker_name="Scarlett")
    await hq.say(t["id"], "find articles")
    [reply] = await hq.wait_agent_replies(t["id"], 1)
    assert reply.startswith("Report: | # | Title |") and "5 Docker Containers" in reply
    task = [j for j in hq.jobs() if j.kind == JobKind.task][0]
    assert task.status == JobStatus.done and task.result["status"] == "done"


def test_old_tool_results_are_trimmed_to_fit_small_context_windows():
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart

    from app.runtime import trim_old_tool_results

    def run(n, size):
        msgs = [ModelRequest(parts=[UserPromptPart("research this")])]
        for i in range(n):
            msgs.append(ModelResponse(parts=[ToolCallPart("fetch_page", {"url": f"u{i}"}, tool_call_id=f"c{i}")]))
            msgs.append(ModelRequest(parts=[ToolReturnPart("fetch_page", {"text": f"{i}" * size}, tool_call_id=f"c{i}")]))
        return msgs

    small = run(3, 1000)
    assert trim_old_tool_results(small) == small  # under budget: untouched
    big = run(6, 12000)
    out = trim_old_tool_results(big)
    contents = [p.content for m in out if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart)]
    assert all(isinstance(c, str) and "shortened from" in c and len(c) < 1400 for c in contents[:3])
    assert contents[3:] == [{"text": f"{i}" * 12000} for i in (3, 4, 5)]  # the latest three kept whole
    # Tool calls and the original messages are left alone.
    assert len(out) == len(big) and isinstance(big[2].parts[0].content, dict)


async def test_the_delegation_thread_appears_immediately_and_updates_in_place(hq, monkeypatch):
    import asyncio

    from app.broker import Broker

    updates = []
    publish = Broker.publish

    async def recording(self, thread_id, type_, **data):
        if type_ == "message_updated":
            updates.append(data["message"]["meta"]["status"])
        await publish(self, thread_id, type_, **data)

    monkeypatch.setattr(Broker, "publish", recording)
    await hq.start_worker(name="m1", pools=["default"])
    await hq.start_worker(name="desk", pools=["desktop"])
    _, _, t = await _team(hq, worker="fake:slow-worker", worker_name="Snake Eyes", worker_pool="desktop")
    await hq.say(t["id"], "open CNN")
    # While Snake Eyes is still working (his model takes 7 s), the thread is already there.
    for _ in range(40):
        events = [m for m in hq.messages(t["id"]) if m.role == Role.event]
        if events and events[0].meta.get("status") == "working":
            break
        await asyncio.sleep(0.1)
    [during] = [m for m in hq.messages(t["id"]) if m.role == Role.event]
    assert during.meta["status"] == "working" and "result" not in during.meta
    assert during.meta["task"] == "Please handle: open CNN" and during.meta["assignee"] == "Snake Eyes"
    # When he finishes, the same message is updated, not a second one added.
    await hq.wait_agent_replies(t["id"], 1, timeout=30)
    [after] = [m for m in hq.messages(t["id"]) if m.role == Role.event]
    assert after.id == during.id and after.meta["status"] == "done"
    assert after.meta["result"]["summary"] == "Worker finished"
    assert updates == ["working", "done"]
