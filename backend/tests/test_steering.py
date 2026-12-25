"""Messages sent while an agent is working: the turn that's running picks them up at its next
action (app/steering.py), instead of a new turn waiting for the whole request to finish."""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import ModelResponse, TextPart, ToolCallPart
from sqlmodel import select

from app import db, nextactions, notifications, steering
from app.config import reload_settings
from app.context import without_turn_context
from app.models import JobStatus, Role, SteeringMessage

from .conftest import SCRIPTS, _instructions
from .test_next_actions import PLAN, _first_prompt, _result, planning_on  # noqa: F401

SEEN: dict[str, list] = {}
GATE: dict[str, asyncio.Event] = {}
SWITCH = """BRIEF: Build a small Zork-style text adventure in Go.
1. Port it to Go | rooms.go and parser.go
2. Test the Go version | play it through"""


def _prompts(messages) -> str:
    """Everything the user side said in this run, the latest note included."""
    out = []
    for m in messages:
        for p in getattr(m, "parts", []):
            if p.part_kind == "user-prompt":
                c = without_turn_context(p.content)
                out.append(c if isinstance(c, str) else " ".join(x for x in c if isinstance(x, str)))
    return "\n---\n".join(out)


async def _hold(name: str) -> None:
    """Stop here the first time, until the test says go on."""
    if name in GATE and name not in SEEN.setdefault("held", []):
        SEEN["held"].append(name)
        await GATE[name].wait()


def planner(answer: str | list[str] = "KEEP"):
    """Three steps of one request each; `answer` is what it decides about your message (a
    list: its answers in turn)."""
    async def fn(messages, info):
        rules, first = _instructions(messages), _first_prompt(messages)
        if rules.startswith("You plan next actions for"):
            SEEN.setdefault("planned", []).append(first)
            return ModelResponse(parts=[TextPart(PLAN)])
        if rules.startswith("You keep the plan of next actions"):
            SEEN.setdefault("weighed", []).append(first)
            SEEN.setdefault("weigh_rules", []).append(rules)
            return ModelResponse(parts=[TextPart(answer if isinstance(answer, str)
                                                 else answer[min(len(SEEN["weighed"]), len(answer)) - 1])])
        if first.startswith("[Next actions: step"):
            n = int(first.split("step ", 1)[1].split(" ", 1)[0])
            SEEN.setdefault("steps", []).append(first)
            await _hold(f"step {n}")
            return _result(info, "done", f"Did step {n}", f"left by step {n}")
        SEEN.setdefault("final", []).append(_prompts(messages))
        await _hold("final")
        return ModelResponse(parts=[TextPart("All done.")])
    fn.plans = True
    return fn


async def one_run(messages, info):
    """A request worked in one go: a tool call, then the reply."""
    said = _prompts(messages)
    SEEN.setdefault("requests", []).append(said)
    called = any(p.part_kind == "tool-return" for m in messages for p in getattr(m, "parts", []))
    if not called:
        await _hold("before tool")
        return ModelResponse(parts=[ToolCallPart("list_skills", {"query": "x"})])
    await _hold("reply")
    return ModelResponse(parts=[TextPart(f"Reply {len(SEEN['requests'])}")])


async def fails_after_message(messages, info):
    """The main model takes the message, then breaks; its fallback has to know about it."""
    SEEN.setdefault("requests", []).append(_prompts(messages))
    if "use metric" in SEEN["requests"][-1]:
        raise RuntimeError("model server unreachable")
    await _hold("before tool")
    return ModelResponse(parts=[ToolCallPart("list_skills", {"query": "x"})])


def rescuer(messages, info):
    SEEN.setdefault("rescue", []).append(_prompts(messages))
    return ModelResponse(parts=[TextPart("Rescued.")])


SCRIPTS.update({"steer-keep": planner(), "steer-switch": planner(SWITCH),
                "steer-stop": planner("STOP the user called it off"),
                "steer-hasty": planner(["STOP The user has switched the request to a Go implementation, "
                                        "which cancels the remaining steps for the Python version.", SWITCH]),
                "steer-one-run": one_run, "steer-breaks": fails_after_message, "steer-rescue": rescuer})


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    SEEN.clear()
    GATE.clear()
    monkeypatch.setenv("AHQ_STOP_POLL", "0.1")


def gate(name: str) -> asyncio.Event:
    GATE[name] = asyncio.Event()
    return GATE[name]


async def until(cond, timeout=10.0):
    for _ in range(int(timeout / 0.02)):
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


def held(name: str):
    return lambda: name in SEEN.get("held", [])


def steer_of(hq, thread_id: str, text: str) -> dict | None:
    return next(m.meta.get("steer") for m in hq.messages(thread_id)
                if m.role == Role.user and m.content == text)


def rows() -> list[SteeringMessage]:
    with db.session() as s:
        return list(s.exec(select(SteeringMessage).order_by(SteeringMessage.created_at)).all())


async def start(hq, model: str, stop_at: str, text="build me a zork inspired text game", **kw):
    """A conversation whose agent is in the middle of `text`, held at `stop_at`."""
    g = gate(stop_at)
    await hq.start_worker()
    agent = await hq.agent(name="Hi-Tech", model=f"fake:{model}", **kw)
    t = await hq.thread(agent["id"])
    await hq.say(t["id"], text)
    await until(held(stop_at))
    return agent, t["id"], g


# --------------------------------------------------------------------------- next actions


async def test_a_message_changes_the_steps_that_are_left(hq, planning_on):  # noqa: F811
    _, t, g = await start(hq, "steer-switch", "step 1")
    r = await hq.http.post(f"/api/threads/{t}/messages", json={"content": "make it in Go instead"})
    assert r.json()["job_id"] == hq.jobs()[0].id  # the running turn's, not a new one
    assert steer_of(hq, t, "make it in Go instead")["status"] == "waiting"
    assert "weighed" not in SEEN  # the step in progress isn't interrupted
    g.set()

    assert await hq.wait_agent_replies(t, 1) == ["All done."]
    assert len(hq.jobs()) == 1  # no second turn
    plan = hq.jobs()[0].plan
    assert [s["title"] for s in plan["steps"]] == ["Write the room map", "Port it to Go", "Test the Go version"]
    assert plan["status"] == "done"
    assert plan["redirected"] == 1 and plan["revisions"] == 0  # it doesn't use up a revision
    weighed, = SEEN["weighed"]
    assert "make it in Go instead" in weighed and "Step 1 (Write the room map) just finished: done." in weighed
    assert "The user sent a message while it was working" in SEEN["weigh_rules"][0]
    # It sees what it's adjusting: your own words, and the remaining steps whole.
    assert "original message:\nbuild me a zork inspired text game" in weighed
    assert "2. Write the parser | parser.py: go, look, take, inventory" in weighed
    assert plan["brief"] == "Build a small Zork-style text adventure in Go."
    assert all("Request: Build a small Zork-style text adventure in Go." in p for p in SEEN["steps"][1:])
    assert "make it in Go" not in SEEN["steps"][0]
    assert all("make it in Go instead" in p for p in SEEN["steps"][1:] + SEEN["final"])
    steer = steer_of(hq, t, "make it in Go instead")
    assert (steer["status"], steer["step"], steer["agent"]) == ("picked_up", 2, "Hi-Tech")


async def test_a_change_of_mind_answered_with_stop_is_asked_about_again(hq, planning_on):  # noqa: F811
    """2026-12-15: "Make it in Go" during a Python build was answered STOP, every remaining
    step was skipped, and the whole rewrite was left to the reply."""
    _, t, g = await start(hq, "steer-hasty", "step 1")
    await hq.say(t, "Make it in Go")
    g.set()
    await hq.wait_agent_replies(t, 1)
    first, check = SEEN["weighed"]
    assert "You answered: STOP" not in first and "You answered: STOP The user has switched" in check
    assert "Make it in Go" in check and "Write the parser | parser.py" in check
    plan = hq.jobs()[0].plan
    assert [(s["title"], s["status"]) for s in plan["steps"]] == [
        ("Write the room map", "done"), ("Port it to Go", "done"), ("Test the Go version", "done")]
    assert plan["status"] == "done" and not plan["stopped_because"]


async def test_messages_sent_together_are_weighed_together(hq, planning_on):  # noqa: F811
    _, t, g = await start(hq, "steer-keep", "step 2")
    await hq.say(t, "add a dragon")
    await hq.say(t, "and a wizard")
    g.set()
    await hq.wait_agent_replies(t, 1)
    weighed, = SEEN["weighed"]
    assert weighed.index("add a dragon") < weighed.index("and a wizard")
    assert [s["title"] for s in hq.jobs()[0].plan["steps"]][-1] == "Test the game"  # kept
    assert "add a dragon" in SEEN["steps"][-1] and "and a wizard" in SEEN["final"][0]


async def test_a_message_during_the_last_step_reaches_the_reply(hq, planning_on):  # noqa: F811
    _, t, g = await start(hq, "steer-keep", "step 3")
    await hq.say(t, "keep the reply short")
    g.set()
    assert await hq.wait_agent_replies(t, 1) == ["All done."]
    assert "keep the reply short" in SEEN["final"][0]
    steer = steer_of(hq, t, "keep the reply short")
    assert steer["status"] == "picked_up" and steer["step"] is None and steer["where"] == "reply"


async def test_a_message_during_the_last_step_can_add_steps(hq, planning_on, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AHQ_PLAN_MAX_STEPS", "3")  # already used up by the plan
    reload_settings()
    _, t, g = await start(hq, "steer-switch", "step 3")
    await hq.say(t, "now port it to Go")
    g.set()
    await hq.wait_agent_replies(t, 1)
    assert [s["status"] for s in hq.jobs()[0].plan["steps"]] == ["done"] * 5


async def test_a_message_can_call_off_the_rest(hq, planning_on):  # noqa: F811
    _, t, g = await start(hq, "steer-stop", "step 1")
    await hq.say(t, "never mind, I found one")
    g.set()
    assert await hq.wait_agent_replies(t, 1) == ["All done."]  # it still replies
    plan = hq.jobs()[0].plan
    assert [s["status"] for s in plan["steps"]] == ["done", "skipped", "skipped"]
    assert plan["stopped_because"] == "the user called it off"
    assert len(SEEN["weighed"]) == 2  # it was asked to make sure, and stood by it


async def test_a_waiting_message_survives_a_worker_restart(hq, planning_on):  # noqa: F811
    _, t, g = await start(hq, "steer-switch", "step 1")
    await hq.say(t, "make it in Go instead")
    await hq.workers[0].stop(graceful=False)
    g.set()
    await hq.start_worker(name="w2", claim_idle_ms=300)
    assert await hq.wait_agent_replies(t, 1, timeout=20) == ["All done."]
    assert len(SEEN["planned"]) == 1 and len(hq.jobs()) == 1
    # Picked up before the interrupted step ran again, so that step was replaced too.
    assert [s["title"] for s in hq.jobs()[0].plan["steps"]] == ["Port it to Go", "Test the Go version"]


async def test_a_message_taken_just_before_a_crash_is_still_weighed(hq, planning_on):  # noqa: F811
    """The worker marked it picked up and died before the plan knew about it."""
    _, t, g = await start(hq, "steer-switch", "step 2")
    await hq.say(t, "make it in Go instead")
    job = hq.jobs()[0]
    await hq.workers[0].stop(graceful=False)
    assert steering.settle(job.id, steering.PICKED_UP)
    g.set()
    await hq.start_worker(name="w2", claim_idle_ms=300)
    await hq.wait_agent_replies(t, 1, timeout=20)
    assert len(SEEN["weighed"]) == 1
    assert [m["text"] for m in hq.jobs()[0].plan["messages"]] == ["make it in Go instead"]


def test_the_planner_is_told_what_was_already_said():
    plan = {"brief": "b", "steps": [], "messages": [{"id": "1", "text": "use Go"}, {"id": "2", "text": "add a dragon"}]}
    text = nextactions.message_prompt(plan, plan["messages"][1:], [])
    assert text.index("already added:\nuse Go") < text.index("new message:\nadd a dragon")


def test_recall_still_matches_the_request_with_messages_added():
    plan = {"brief": "Build a game", "messages": [{"id": "1", "text": "use Go"}],
            "steps": [{"n": 1, "title": "Map", "details": "five rooms", "status": "pending"}]}
    step = nextactions.recall_text(nextactions.step_prompt(plan, plan["steps"][0], "build me a game"))
    assert step == "Build a game\n1. Map\nfive rooms"
    assert nextactions.recall_text(nextactions.final_prompt("build me a game", plan, worker=False)).startswith(
        "build me a game\n\nWhile you worked on this, the user added")


# --------------------------------------------------------------------------- one run


async def test_one_run_gets_it_with_the_next_model_request(hq):
    _, t, g = await start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    await hq.say(t, "only the network ones")
    g.set()
    assert await hq.wait_agent_replies(t, 1) == ["Reply 2"]
    assert len(hq.jobs()) == 1
    assert "only the network ones" not in SEEN["requests"][0]
    assert SEEN["requests"][1].endswith("only the network ones") and steering.NOTE in SEEN["requests"][1]
    assert steer_of(hq, t, "only the network ones")["status"] == "picked_up"
    # It's part of the conversation's history from then on.
    await hq.say(t, "thanks")
    await hq.wait_agent_replies(t, 2)
    assert SEEN["requests"][-1].count("only the network ones") == 1


async def test_too_late_for_this_turn_it_gets_one_of_its_own(hq):
    _, t, g = await start(hq, "steer-one-run", "reply", text="what skills do we have?")
    await hq.say(t, "and which are stale?")
    g.set()
    await hq.wait_agent_replies(t, 2)
    first, second = hq.jobs()
    assert second.task == "and which are stale?" and second.status == JobStatus.done
    assert [r.status for r in rows()] == ["queued"]
    assert steer_of(hq, t, "and which are stale?") is None  # an ordinary message again
    assert sum(m.content == "and which are stale?" for m in hq.messages(t)) == 1


async def test_a_turn_that_ended_meanwhile_never_swallows_a_message(hq, monkeypatch):
    await hq.start_worker()
    agent = await hq.agent(name="Hi-Tech", model="fake:echo")
    t = (await hq.thread(agent["id"]))["id"]
    await hq.say(t, "hello")
    await hq.wait_agent_replies(t, 1)
    done = hq.jobs()[0]
    monkeypatch.setattr(steering, "running_turn", lambda *_: done)  # it looked busy a moment ago
    await hq.say(t, "are you there?")
    assert await hq.wait_agent_replies(t, 2) == ["You said: hello", "You said: are you there?"]
    assert steer_of(hq, t, "are you there?") is None


async def test_a_message_its_turn_left_behind_gets_a_turn(hq):
    """The turn finished without passing it on (a worker from before this existed, or one
    that died right there): the reconcile loop notices."""
    _, t, g = await start(hq, "steer-one-run", "reply", text="what skills do we have?")
    g.set()
    await hq.wait_agent_replies(t, 1)
    msg = await hq.runtime.save_message(t, Role.user, "and which are stale?", steer={"status": "waiting"})
    steering.add(hq.jobs()[0], message_id=msg.id, text=msg.content, meta={"message_id": msg.id})
    await hq.runtime.release_left_messages()
    await hq.runtime.release_left_messages()  # once only
    await hq.wait_agent_replies(t, 2)
    assert len(hq.jobs()) == 2 and steer_of(hq, t, "and which are stale?") is None


async def test_a_new_attempt_is_given_what_the_lost_one_took(hq):
    _, t, g = await start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    hold_reply = gate("reply")
    await hq.say(t, "only the network ones")
    g.set()
    await until(held("reply"))  # it has the message now
    await hq.workers[0].stop(graceful=False)
    hold_reply.set()
    SEEN["requests"].clear()
    await hq.start_worker(name="w2", claim_idle_ms=300)
    await hq.wait_agent_replies(t, 1, timeout=20)
    assert all(r.count("only the network ones") == 1 for r in SEEN["requests"])


async def test_the_fallback_model_knows_about_it_too(hq):
    _, t, g = await start(hq, "steer-breaks", "before tool", text="how far is the moon?",
                          fallback_model="fake:steer-rescue")
    await hq.say(t, "use metric units")
    g.set()
    assert await hq.wait_agent_replies(t, 1) == ["Rescued."]
    assert SEEN["rescue"][0].count("use metric units") == 1


# --------------------------------------------------------------------------- Stop, huddles, the rest


async def test_stop_drops_what_was_waiting_and_a_message_after_it_is_new_work(hq):
    _, t, g = await start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    await hq.say(t, "only the network ones")
    assert (await hq.http.post(f"/api/threads/{t}/stop")).status_code == 200
    await hq.say(t, "tell me a joke instead")  # right away, maybe before the worker noticed
    g.set()
    await until(lambda: len(hq.jobs()) == 2 and hq.jobs()[1].status == JobStatus.done)
    assert hq.jobs()[0].error == "Stopped by you."
    assert steer_of(hq, t, "only the network ones")["status"] == "stopped"
    assert steer_of(hq, t, "tell me a joke instead") is None
    assert [r.status for r in rows()] == ["stopped"]


async def test_another_huddle_member_still_gets_its_own_turn(hq):
    _, t, g = await start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    await hq.agent(name="Duke", model="fake:echo")
    await hq.say(t, "@Duke what do you think?")
    await until(lambda: any(j.status == JobStatus.done for j in hq.jobs()))  # while the first one works
    assert len(hq.jobs()) == 2 and not rows()
    g.set()
    await hq.wait_agent_replies(t, 2)


async def test_the_reply_goes_to_the_chat_the_message_came_from(hq, monkeypatch):
    from app.models import NotificationChannel

    sent = []

    async def deliver(notice, ch, chat_ids=None):
        sent.append((ch.id, chat_ids, notice.body))
        return True
    with db.session() as s:
        s.add(NotificationChannel(id="tg1", name="Phone", kind="telegram", enabled=True))
        s.commit()
    monkeypatch.setattr(notifications, "deliver", deliver)
    _, t, g = await start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    await hq.runtime.enqueue_turn(t, "only the network ones", steer=True, channel_id="tg1", chat_id="42")
    g.set()
    await hq.wait_agent_replies(t, 1)
    assert ("tg1", ["42"], "Reply 2") in sent


async def test_files_sent_with_it_are_passed_on(hq):
    _, t, g = await start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    up = await hq.http.post(f"/api/threads/{t}/attachments", files={"files": ("list.txt", b"ospf", "text/plain")})
    assert up.status_code in (200, 201), up.text
    r = await hq.http.post(f"/api/threads/{t}/messages",
                           json={"content": "only these", "attachment_ids": [up.json()[0]["id"]]})
    assert r.status_code == 202
    g.set()
    await hq.wait_agent_replies(t, 1)
    assert "only these" in SEEN["requests"][1] and "list.txt" in SEEN["requests"][1]


async def test_deleting_the_agent_removes_them(hq):
    agent, t, g = await start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    await hq.say(t, "only the network ones")
    g.set()
    await hq.wait_agent_replies(t, 1)
    assert len(rows()) == 1
    assert (await hq.http.delete(f"/api/agents/{agent['id']}")).status_code == 204  # disabled first
    r = await hq.http.delete(f"/api/agents/{agent['id']}/permanent")
    assert r.status_code < 300, r.text
    assert not rows()
