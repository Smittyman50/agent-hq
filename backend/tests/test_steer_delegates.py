"""Steering agents that work for another agent: delegates, sub-agents and goal team members
(Runtime.steer_job), and what whoever handed out the work hears about it."""

from __future__ import annotations

import asyncio
import re

import pytest
from pydantic_ai import ModelResponse, TextPart, ToolCallPart

from app import db, notifications
from app.models import Job, JobKind, Role, WorkItem

from .conftest import SCRIPTS, _instructions
from .test_goal_teams import TEAM, _crew, _goal, _reset, run_until
from .test_next_actions import PLAN, _first_prompt, _result, planning_on  # noqa: F401
from .test_notifications import _last_to, _paired, _until, tg  # noqa: F401
from .test_send_now import GO, _returns, replies
from .test_steering import _prompts, rows, until

FOREVER = 3600
SEEN: dict[str, list] = {}
DONE: dict[str, asyncio.Event] = {}


async def lead(messages, info):
    """Hands work to its first team member (in the background if asked to), and passes on what it hears."""
    said, got = _prompts(messages), _returns(messages)
    last = said.rsplit("---\n", 1)[-1]
    SEEN.setdefault("lead", []).append(said)
    if "[The user wrote this to" in last:
        return ModelResponse(parts=[TextPart("Looked in the attic for you.")])
    if "[Background job" in last:
        SEEN.setdefault("reports", []).append(last)
        return ModelResponse(parts=[TextPart("Scarlett reported back.")])
    if not got:
        team = re.findall(r"^- ([^:]+):", _instructions(messages).partition(
            "Team members you can delegate to:")[2], re.M)
        return ModelResponse(parts=[ToolCallPart("delegate", {
            "agent_name": team[0], "task": "dig something up", "background": "in the background" in said})])
    SEEN.setdefault("result", []).append(got[-1].content)
    return ModelResponse(parts=[TextPart("Here's what Scarlett found.")])


async def digger(messages, info):
    """Digs until it's told where, or let go."""
    said = _prompts(messages)
    SEEN.setdefault("digger", []).append(said)
    if "garden" not in said:
        await DONE.setdefault("dig", asyncio.Event()).wait()
        return _result(info, "done", "Dug anywhere")
    return _result(info, "done", "Dug in the garden")


async def noting_digger(messages, info):
    """Makes a note first, so it has used a request by the time it digs."""
    if not _returns(messages):
        return ModelResponse(parts=[ToolCallPart("note", {"text": "bring a spade"})])
    return await digger(messages, info)


async def planned(messages, info):
    """A delegate that breaks its task into next actions; the first waits to be interrupted."""
    rules, first, said = _instructions(messages), _first_prompt(messages), _prompts(messages)
    if rules.startswith("You plan next actions for"):
        return ModelResponse(parts=[TextPart(PLAN)])
    if rules.startswith("You keep the plan of next actions"):
        SEEN.setdefault("weighed", []).append(first)
        return ModelResponse(parts=[TextPart(GO)])
    if first.startswith("[Next actions: step") and "in Go" not in said:
        SEEN.setdefault("hung", []).append(said)
        await asyncio.sleep(FOREVER)
    return _result(info, "done", "Did it in Go")
planned.plans = True


async def middle(messages, info):
    """A delegate with a delegate of its own: interrupted while it waits, it waits for it again."""
    said, got = _prompts(messages), _returns(messages)
    if not got:
        return ModelResponse(parts=[ToolCallPart("delegate", {"agent_name": "Digger", "task": "dig"})])
    if len(got) == 1:
        SEEN.setdefault("left", []).append(str(got[0].content))
        job = re.search(r"job (\w+)\)", str(got[0].content)).group(1)
        return ModelResponse(parts=[ToolCallPart("wait_for_job", {"job_id": job})])
    return _result(info, "done", f"Digger says: {got[-1].content['summary']}; {'metric' in said}")


SCRIPTS.update({"sd-middle": middle, "sd-lead": lead, "sd-digger": digger, "sd-noter": noting_digger, "sd-planned": planned})


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    SEEN.clear()
    DONE.clear()
    monkeypatch.setenv("AHQ_STOP_POLL", "0.1")


async def working(hq, text="find me something", model="sd-digger", sees="digger", **kw) -> tuple[str, Job]:
    """Duke has handed Scarlett a task, and she's on it."""
    await hq.start_worker(**kw)
    w = await hq.agent(name="Scarlett", description="Digs", model=f"fake:{model}")
    d = await hq.agent(name="Duke", description="Lead", model="fake:sd-lead", delegates=[w["id"]])
    t = await hq.thread(d["id"])
    await hq.say(t["id"], text)
    await until(lambda: SEEN.get(sees))
    return t["id"], task_of(hq)


def task_of(hq) -> Job:
    return next(j for j in hq.jobs() if j.kind == JobKind.task)


async def steer(hq, job: Job, text: str, send_now: bool = False):
    return await hq.http.post(f"/api/jobs/{job.id}/messages", json={"content": text, "now": send_now})


def note_on(hq, t: str, text: str) -> dict:
    return next(m.meta for m in hq.messages(t) if m.content == text)


async def test_send_now_interrupts_the_delegate_and_its_lead_hears_of_it(hq):
    t, job = await working(hq)
    r = await steer(hq, job, "try the garden", True)
    assert r.status_code == 202, r.text
    assert await hq.wait_agent_replies(t, 1) == ["Here's what Scarlett found."]
    # It went to Scarlett, who was told who it's from and to say what she did about it.
    assert "try the garden" in SEEN["digger"][1] and "the task Duke gave you" in SEEN["digger"][1]
    [got] = SEEN["result"]
    assert got["summary"] == "Dug in the garden"
    assert "the user wrote to them directly: “try the garden”" in got["user_said"]
    meta = note_on(hq, t, "try the garden")
    assert meta["kind"] == "to_delegate" and meta["to"] == "Scarlett" and meta["job_id"] == job.id
    assert meta["steer"]["status"] == "picked_up" and meta["steer"]["where"] == "interrupted"
    # Duke's own turn wasn't interrupted, and nothing was started for the message.
    assert len(hq.jobs()) == 2 and len(SEEN["lead"]) == 2
    # It isn't something you said to the conversation: an agent waiting for an answer there would take it for one.
    assert [m.content for m in hq.messages(t) if m.role == Role.user] == ["find me something"]


async def test_a_waiting_one_can_be_sent_now_after_all(hq):
    t, job = await working(hq)
    msg = (await steer(hq, job, "try the garden")).json()
    await asyncio.sleep(0.4)
    assert len(SEEN["digger"]) == 1 and note_on(hq, t, "try the garden")["steer"]["status"] == "waiting"
    r = await hq.http.post(f"/api/threads/{t}/messages/{msg['id']}/now")
    assert r.json() == {"interrupting": True}
    await hq.wait_agent_replies(t, 1)
    assert SEEN["result"][0]["summary"] == "Dug in the garden"


async def test_a_background_tasks_report_says_so_too(hq):
    t, job = await working(hq, "do it in the background")
    await steer(hq, job, "try the garden", True)
    await until(lambda: "Scarlett reported back." in replies(hq, t))
    assert "the user wrote to them directly: “try the garden”" in SEEN["reports"][0]


async def test_a_delegates_own_next_actions_are_replanned(hq, planning_on):  # noqa: F811
    t, job = await working(hq, model="sd-planned", sees="hung")
    await steer(hq, job, "do it in Go", True)
    await hq.wait_agent_replies(t, 1)
    [weighed] = SEEN["weighed"]
    assert "The task as it was given:\ndig something up" in weighed and "do it in Go" in weighed
    assert "original message" not in weighed
    assert SEEN["result"][0]["summary"] == "Did it in Go"


async def test_too_late_for_the_delegate_the_lead_gets_it_in_its_running_turn(hq):
    t, job = await working(hq, "find it")
    await steer(hq, job, "look in the attic")  # waits for a next action that never comes
    DONE["dig"].set()
    await until(lambda: (note_on(hq, t, "look in the attic")["steer"] or {}).get("passed_from") == "Scarlett")
    await until(lambda: "Looked in the attic for you." in replies(hq, t))
    told = next(p for p in SEEN["lead"] if "look in the attic" in p)
    assert "[The user wrote this to Scarlett" in told and "dig something up" in told
    assert [r.status for r in rows() if r.job_id == job.id] == ["queued"]
    assert note_on(hq, t, "look in the attic")["steer"]["agent"] == "Duke"


async def test_too_late_with_the_lead_idle_it_gets_a_turn(hq):
    t, job = await working(hq, "do it in the background")
    await until(lambda: len(replies(hq, t)) == 1)
    await steer(hq, job, "look in the attic")
    DONE["dig"].set()
    await until(lambda: "Looked in the attic for you." in replies(hq, t))
    await until(lambda: note_on(hq, t, "look in the attic")["steer"]["status"] in ("passed_on", "picked_up"))
    assert any("[Background job" in p for p in SEEN["lead"])  # and it still heard the result


async def test_a_task_that_ended_while_you_were_writing(hq):
    t, job = await working(hq)
    DONE["dig"].set()
    await hq.wait_agent_replies(t, 1)
    r = await steer(hq, job, "try the garden", True)
    assert r.status_code == 409 and "Scarlett has already finished" in r.json()["detail"]
    turn = next(j for j in hq.jobs() if j.kind == JobKind.turn)
    assert (await steer(hq, turn, "hi")).status_code == 404  # that's a chat, not a task
    assert (await hq.http.post("/api/jobs/nope/messages", json={"content": "x"})).status_code == 404
    assert (await steer(hq, job, "  ")).status_code == 422
    assert not rows()


async def test_stop_drops_what_the_delegate_hadnt_read(hq):
    t, job = await working(hq)
    await steer(hq, job, "look in the attic")
    await hq.http.post(f"/api/threads/{t}/stop")
    await until(lambda: note_on(hq, t, "look in the attic")["steer"]["status"] == "stopped")
    await asyncio.sleep(0.4)
    assert len(hq.jobs()) == 2


async def test_a_task_still_in_the_queue_can_be_steered(hq):
    w = await hq.agent(name="Scarlett", description="Digs", model="fake:sd-digger")
    d = await hq.agent(name="Duke", description="Lead", model="fake:sd-lead", delegates=[w["id"]])
    t = await hq.thread(d["id"])
    job = await hq.runtime._submit(Job(kind=JobKind.task, origin_thread_id=t["id"], assignee_agent_id=w["id"],
                                       requester_agent_id=d["id"], task="dig", depth=1, background=True,
                                       chain=[d["id"], w["id"]], pool="default"))
    assert (await steer(hq, job, "try the garden")).status_code == 202
    await hq.start_worker()
    await until(lambda: "Scarlett reported back." in replies(hq, t["id"]))
    assert "try the garden" in SEEN["digger"][0]


async def test_a_sub_agents_limits_cover_the_whole_task(hq, monkeypatch):
    from app import runtime as rt

    made: list[int] = []
    real = rt.UsageLimits
    monkeypatch.setattr(rt, "UsageLimits", lambda **kw: made.append(kw["request_limit"]) or real(**kw))
    await hq.start_worker()
    a = await hq.agent(name="Duke", model="fake:spawner", subagent_mode="allowed", subagent_limits={
        "concurrent": 2, "per_task": 2, "per_day": 5, "max_minutes": 5, "max_requests": 12,
        "models": [{"provider_id": None, "model": "fake:sd-noter"}], "tool_server_ids": None})
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "dig it up")
    await until(lambda: SEEN.get("digger"))
    job = task_of(hq)
    assert (await steer(hq, job, "try the garden", True)).status_code == 202
    [reply] = await hq.wait_agent_replies(t["id"], 1)
    assert "Dug in the garden" in reply
    assert 12 in made and 11 in made  # the request it had used before came off


async def test_interrupting_a_delegate_that_waits_on_its_own(hq):
    await hq.start_worker()
    dig = await hq.agent(name="Digger", description="Digs", model="fake:sd-digger")
    w = await hq.agent(name="Scarlett", description="Research", model="fake:sd-middle", delegates=[dig["id"]])
    d = await hq.agent(name="Duke", description="Lead", model="fake:sd-lead", delegates=[w["id"]])
    t = await hq.thread(d["id"])
    await hq.say(t["id"], "find it")
    await until(lambda: SEEN.get("digger"))
    job = next(j for j in hq.jobs() if j.assignee_agent_id == w["id"])
    await steer(hq, job, "use metric", True)
    await until(lambda: SEEN.get("left"))
    assert "goes to the agent leading the conversation, not to you" in SEEN["left"][0]
    assert "you'll be woken" not in SEEN["left"][0]
    DONE["dig"].set()
    assert await hq.wait_agent_replies(t["id"], 1) == ["Here's what Scarlett found."]
    assert SEEN["result"][0]["summary"] == "Digger says: Dug anywhere; True"
    await asyncio.sleep(0.4)
    assert len(hq.jobs()) == 3 and len(SEEN["digger"]) == 1  # Digger wasn't touched, nor reported twice


# --------------------------------------------------------------------------- goal teams


async def test_a_goal_team_member_is_steered_from_the_board(hq):
    _reset()
    TEAM["delay"] = 3.0
    await hq.start_worker(concurrency=6)
    breaker, lifeline = await _crew(hq)
    TEAM["agents"] = ["Breaker", "Lifeline"]
    boss = await hq.agent(name="Mainframe", model="fake:agent-lead", goal_team_size=3,
                          delegates=[breaker["id"], lifeline["id"]])
    g = await _goal(hq, boss["id"])
    await run_until(hq, lambda: len(TEAM["tasks"]) == 2)
    acts = (await hq.http.get(f"/api/work-items/{g['id']}")).json()["actions"]
    core = next(a for a in acts if a["title"] == "Audit core switch")
    assert core["job_id"] and not next(a for a in acts if a["title"] == "Write the VLAN notes")["job_id"]
    with db.session() as s:
        job = s.get(Job, core["job_id"])
    TEAM["delay"] = 0.1
    assert (await steer(hq, job, "skip VLAN 1", True)).status_code == 202

    def result():
        with db.session() as s:
            return s.get(WorkItem, core["id"]).result
    await run_until(hq, lambda: result())
    assert result().startswith("found 3 VLANs") and "“skip VLAN 1”" in result()


# --------------------------------------------------------------------------- Telegram


async def _delegation_notices(hq, ch) -> None:
    r = await hq.http.put(f"/api/notifications/channels/{ch['id']}", json={
        "name": "Phone", "kind": "telegram", "routes": [{"types": ["delegation"], "agent_ids": []}]})
    assert r.status_code == 200, r.text


async def test_replying_to_a_delegation_notice_steers_that_agent(hq, tg):  # noqa: F811
    ch = await _paired(hq, tg)
    await _delegation_notices(hq, ch)
    t, job = await working(hq)
    n = await _until(lambda: [m for m in tg.sent() if "Duke handed work to Scarlett" in m["text"]])
    assert "dig something up" in n[0]["text"]
    tg.push(tg.user_message("/now try the garden", reply_to=n[0]["message_id"]))
    await hq.wait_agent_replies(t, 1)
    assert SEEN["result"][0]["summary"] == "Dug in the garden"
    assert note_on(hq, t, "try the garden")["to"] == "Scarlett"
    # Once the task is over, a reply goes to the conversation.
    tg.push(tg.user_message("thanks", reply_to=n[0]["message_id"]))
    await until(lambda: [m for m in hq.messages(t) if m.role == Role.user and m.content == "thanks"])


async def test_now_interrupts_the_agent_you_chat_with(hq, tg):  # noqa: F811
    d = await hq.agent(name="Scarlett", model="fake:sd-digger")
    ch = await _paired(hq, tg, default_agent_id=d["id"])
    await hq.start_worker()
    tg.push(tg.user_message("dig"))
    await until(lambda: SEEN.get("digger"))
    tg.push(tg.user_message("/now"))
    await _until(lambda: "Write the message after it" in _last_to(tg)["text"])
    tg.push(tg.user_message("/now try the garden"))
    await until(lambda: len(SEEN["digger"]) == 2)
    assert "try the garden" in SEEN["digger"][1] and len(hq.jobs()) == 1
    assert ch and rows()[0].now


def test_delegation_notices_only_go_where_asked_for():
    from app.models import Notice, NotificationRoute

    n = Notice(type="delegation", agent_name="Scarlett")
    assert "delegation" not in notifications.DEFAULT_CHAT_TYPES
    assert not notifications.matches(NotificationRoute(channel_id="c", types=[]), n, {})
    assert notifications.matches(NotificationRoute(channel_id="c", types=["delegation"]), n, {})
    assert notifications.matches(NotificationRoute(channel_id="c", types=[]), Notice(type="goal_blocked"), {})
