"""Send now: a message that interrupts what the agent is doing (app/interrupt.py)."""

from __future__ import annotations

import asyncio
import re

import pytest
from pydantic_ai import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart

from app import db, interrupt, nextactions, steering
from app.models import JobKind, JobStatus, Role, ToolApproval

from .conftest import SCRIPTS, _instructions, _tool_returns
from .test_next_actions import PARALLEL_PLAN, PLAN, _first_prompt, _result, planning_on  # noqa: F401
from .test_steering import _prompts, rows, steer_of, until

SEEN: dict[str, list] = {}
GO = "BRIEF: The game, in Go.\n1. Port it to Go | rooms.go\n2. Test the Go version | play it"
FOREVER = 3600


def _returns(messages) -> list[ToolReturnPart]:
    return [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]


async def stuck_thinking(messages, info):
    """Never gets anywhere until it's told something."""
    said = _prompts(messages)
    SEEN.setdefault("requests", []).append(said)
    if "use metric" not in said:
        await asyncio.sleep(FOREVER)
    return ModelResponse(parts=[TextPart(f"Reply to: {said.splitlines()[-1]}")])


def planner(answer: str, plan: str = PLAN, stuck: tuple = ("step 1",)):
    """Steps make one note, then hang until a message reaches them; `answer` is what becomes
    of the plan."""
    async def fn(messages, info):
        rules, first = _instructions(messages), _first_prompt(messages)
        if rules.startswith("You plan next actions for"):
            return ModelResponse(parts=[TextPart(plan)])
        if rules.startswith("You keep the plan of next actions"):
            SEEN.setdefault("weighed", []).append(first)
            return ModelResponse(parts=[TextPart(answer)])
        said = _prompts(messages)
        if first.startswith("[Next actions: step"):
            n = int(first.split("step ", 1)[1].split(" ", 1)[0])
            if not _returns(messages):
                return ModelResponse(parts=[ToolCallPart("note", {"text": f"step {n} under way"})])
            SEEN.setdefault("steps", []).append((n, said, len(_returns(messages))))
            if f"step {n}" in stuck and "in Go" not in said:
                SEEN.setdefault("hung", []).append(n)
                await asyncio.sleep(FOREVER)
            return _result(info, "done", f"Did step {n}")
        SEEN.setdefault("final", []).append(said)
        if "reply" in stuck and "in Go" not in said:
            SEEN.setdefault("hung", []).append("reply")
            await asyncio.sleep(FOREVER)
        return ModelResponse(parts=[TextPart("All done.")])
    fn.plans = True
    return fn


def lead(after: str):
    """Hands work to its first team member and waits; interrupted, it does `after`."""
    async def fn(messages, info):
        said, got = _prompts(messages), _returns(messages)
        if said.rsplit("---\n", 1)[-1].startswith("[Background job"):
            SEEN.setdefault("reports", []).append(said)
            return ModelResponse(parts=[TextPart("Scarlett reported back.")])
        if not got:
            team = re.findall(r"^- ([^:]+):", _instructions(messages).partition(
                "Team members you can delegate to:")[2], re.M)
            return ModelResponse(parts=[ToolCallPart("delegate", {"agent_name": team[0], "task": "dig"})])
        left = str(got[0].content)
        SEEN.setdefault("left", []).append(left)
        job = re.search(r"job (\w+)\)", left)
        if after != "reply" and len(got) == 1 and job:
            return ModelResponse(parts=[ToolCallPart(after, {"job_id": job.group(1)})])
        SEEN.setdefault("after", []).append(got[-1].content)
        return ModelResponse(parts=[TextPart("Answering you now.")])
    return fn


DIG = {"go": None, "started": 0}


async def digger(messages, info):
    DIG["started"] += 1
    await DIG["go"].wait()
    return _result(info, "done", "Dug it up") if info.output_tools else ModelResponse(parts=[TextPart("Dug")])


SCRIPTS.update({
    "now-stuck": stuck_thinking, "now-keep": planner("KEEP"), "now-go": planner(GO),
    "now-stop": planner("STOP called off"),
    "now-parallel": planner("KEEP", PARALLEL_PLAN, ("step 1", "step 2", "step 3")),
    "now-parallel-go": planner(GO, PARALLEL_PLAN, ("step 2",)),
    "now-reply-keep": planner("KEEP", stuck=("reply",)), "now-reply-go": planner(GO, stuck=("reply",)),
    "lead-replies": lead("reply"), "lead-waits": lead("wait_for_job"), "lead-stops": lead("stop_job"),
    "digger": digger})


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    SEEN.clear()
    DIG.update(go=asyncio.Event(), started=0)
    monkeypatch.setenv("AHQ_STOP_POLL", "0.1")


async def now(hq, t: str, text: str) -> None:
    r = await hq.http.post(f"/api/threads/{t}/messages", json={"content": text, "now": True})
    assert r.status_code == 202, r.text


async def begin(hq, model: str, text="build me a zork inspired text game", **kw) -> str:
    await hq.start_worker(**kw)
    agent = await hq.agent(name="Hi-Tech", model=f"fake:{model}")
    t = await hq.thread(agent["id"])
    await hq.say(t["id"], text)
    return t["id"]


def statuses(plan: dict) -> list[tuple[str, str]]:
    return [(s["title"], s["status"]) for s in plan["steps"]]


# --------------------------------------------------------------------------- one run


async def test_it_cuts_off_a_model_request_and_goes_on_with_the_message(hq):
    t = await begin(hq, "now-stuck", "how far is the moon?")
    await until(lambda: SEEN.get("requests"))
    await now(hq, t, "use metric units")
    assert await hq.wait_agent_replies(t, 1) == ["Reply to: use metric units"]
    assert len(hq.jobs()) == 1 and hq.jobs()[0].status == JobStatus.done and hq.jobs()[0].attempts == 1
    said = SEEN["requests"][-1]
    assert said.startswith("how far is the moon?") and steering.NOW_NOTE in said
    steer = steer_of(hq, t, "use metric units")
    assert (steer["status"], steer["where"], steer["step"]) == ("picked_up", "interrupted", None)


async def test_a_waiting_message_can_be_sent_now_after_all(hq):
    t = await begin(hq, "now-stuck", "how far is the moon?")
    await until(lambda: SEEN.get("requests"))
    await hq.say(t, "use metric units")
    await asyncio.sleep(0.5)
    assert steer_of(hq, t, "use metric units")["status"] == "waiting"  # not by itself
    mid = next(m.id for m in hq.messages(t) if m.content == "use metric units")
    r = await hq.http.post(f"/api/threads/{t}/messages/{mid}/now")
    assert r.json() == {"interrupting": True}
    assert await hq.wait_agent_replies(t, 1) == ["Reply to: use metric units"]
    assert (await hq.http.post(f"/api/threads/{t}/messages/{mid}/now")).json() == {"interrupting": False}
    assert (await hq.http.post(f"/api/threads/{t}/messages/nope/now")).status_code == 404


async def test_with_nothing_running_its_an_ordinary_message(hq):
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model="fake:echo")
    t = (await hq.thread(a["id"]))["id"]
    await now(hq, t, "hello")
    assert await hq.wait_agent_replies(t, 1) == ["You said: hello"] and not rows()


async def test_stop_still_stops_after_an_interruption(hq):
    t = await begin(hq, "now-stuck", "how far is the moon?")
    await until(lambda: SEEN.get("requests"))
    await now(hq, t, "take your time")  # it gets stuck again
    await until(lambda: len(SEEN["requests"]) == 2)
    assert (await hq.http.post(f"/api/threads/{t}/stop")).json()["stopped"] == 1
    await until(lambda: hq.jobs()[0].status == JobStatus.failed)
    assert hq.jobs()[0].error == "Stopped by you."


# --------------------------------------------------------------------------- the transcript


def test_calls_that_finished_keep_their_results_and_cut_ones_say_so():
    asked = ModelRequest(parts=[UserPromptPart("go")])
    calls = ModelResponse(parts=[ToolCallPart("fast", {}, tool_call_id="a"), ToolCallPart("slow", {}, tool_call_id="b"),
                                 ToolCallPart("delegate", {}, tool_call_id="c")])
    half = ModelRequest(parts=[ToolReturnPart("fast", "42", tool_call_id="a")], state="interrupted")
    msgs, cut = interrupt.closed([asked, calls, half], {"c": "still working"})
    assert cut == ["slow", "delegate"] and len(msgs) == 3 and msgs[-1].state != "interrupted"
    assert {p.tool_call_id: p.content for p in msgs[-1].parts} == {
        "a": "42", "b": interrupt.CUT_OFF, "c": "still working"}
    assert interrupt.closed([asked, calls]) [1] == ["fast", "slow", "delegate"]  # none had finished
    assert interrupt.closed([asked]) == ([asked], [])
    on = interrupt.carry_on([asked], "wait")
    assert [p.content for p in on[-1].parts] == ["go", "wait"] and len(asked.parts) == 1  # a copy
    said = ModelResponse(parts=[TextPart("so far")])
    assert isinstance(interrupt.carry_on([asked, said], "wait")[-1], ModelRequest)


async def test_a_call_that_may_change_something_finishes_first(hq, monkeypatch):
    """A lab change in progress isn't cut off; a read is."""
    monkeypatch.setattr(steering, "waiting", lambda *a, **k: True)
    from app.config import reload_settings
    reload_settings()
    await hq.broker.request_interrupt("j1")
    log = []

    async def work(cuttable: bool):
        with interrupt.finishes(cuttable):
            await asyncio.sleep(0.6)
            log.append("finished")
        await asyncio.sleep(FOREVER)

    for cuttable, want in ((False, ["finished"]), (True, [])):
        log.clear()
        w = interrupt.Watcher(hq.broker, "j1")
        watching = asyncio.create_task(w.watch())
        with pytest.raises(interrupt.Interrupted):
            await asyncio.wait_for(w.run(work(cuttable), []), 5)
        watching.cancel()
        assert log == want


async def test_which_tool_server_calls_are_safe_to_cut():
    """Read-only ones, and ones whose tool says so; anything else is taken to change things."""
    from types import SimpleNamespace as NS

    from app.runtime import ApprovalToolset

    held = []

    class Inner:
        async def call_tool(self, name, args, ctx, tool):
            held.append(interrupt.current.get().holding)
            return "ok"

    run = interrupt.CuttableRun()
    token = interrupt.current.set(run)
    try:
        for metadata in ({"meta": {"agent_hq/approval": "allow"}},
                         {"meta": {"agent_hq/approval": "allow", "agent_hq/interrupt": "ok"}},
                         {"meta": {"agent_hq/approval": "allow"}, "annotations": {"readOnlyHint": True}}):
            ts = ApprovalToolset(Inner(), server_id="s", server_name="lab", rules={})
            deps = NS(replay=None, agent_id="a", job_id=None, thread_id="t", cautious=False)
            await ts.call_tool("restart", {}, NS(deps=deps), NS(tool_def=NS(metadata=metadata)))
    finally:
        interrupt.current.reset(token)
    assert held == [1, 0, 0] and run.holding == 0


# --------------------------------------------------------------------------- next actions


async def test_a_kept_step_goes_on_from_where_it_was(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-keep")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "add a dragon, still in Go")
    assert await hq.wait_agent_replies(t, 1) == ["All done."]
    plan = hq.jobs()[0].plan
    assert statuses(plan) == [("Write the room map", "done"), ("Write the parser", "done"), ("Test the game", "done")]
    assert plan["status"] == "done" and not any("cut" in s or "cut_work" in s for s in plan["steps"])
    weighed, = SEEN["weighed"]
    assert "1. [interrupted] Write the room map" in weighed
    assert "was interrupted by the message. What it had done:" in weighed and "note" in weighed
    before, after = [s for s in SEEN["steps"] if s[0] == 1]
    assert before[2] == after[2] == 1  # its note was there already: it didn't start over
    assert steering.NOW_NOTE in after[1] and "add a dragon" in after[1] and "still on this step" in after[1]
    steer = steer_of(hq, t, "add a dragon, still in Go")
    assert (steer["where"], steer["step"]) == ("interrupted", 1)


async def test_a_step_that_no_longer_fits_hands_on_what_it_did(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-go")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "make it in Go")
    assert await hq.wait_agent_replies(t, 1) == ["All done."]
    plan = hq.jobs()[0].plan
    assert statuses(plan) == [("Write the room map", "replaced"), ("Port it to Go", "done"),
                              ("Test the Go version", "done")]
    assert plan["status"] == "done" and plan["redirected"] == 1  # the cut step doesn't count against it
    port = next(said for n, said, _ in SEEN["steps"] if n == 2)
    assert "What step 1 left for the next steps:" in port and "1 tool calls: note" in port


async def test_calling_it_off_mid_step(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-stop")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "never mind")
    assert await hq.wait_agent_replies(t, 1) == ["All done."]
    assert [s for _, s in statuses(hq.jobs()[0].plan)] == ["stopped", "skipped", "skipped"]


async def test_steps_side_by_side_are_all_interrupted(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-parallel", "check my three hosts for me")
    await until(lambda: len(SEEN.get("hung", [])) == 3)
    await now(hq, t, "write the checks in Go")
    assert await hq.wait_agent_replies(t, 1) == ["All done."]
    assert len(SEEN["weighed"]) == 1 and SEEN["weighed"][0].count("was interrupted by the message") == 3
    assert [s for _, s in statuses(hq.jobs()[0].plan)] == ["done"] * 4
    assert sorted(n for n, _, _ in SEEN["steps"]) == [1, 1, 2, 2, 3, 3, 4]


async def test_replacing_one_of_several_keeps_the_numbers_straight(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-parallel-go", "check my three hosts for me")
    await until(lambda: SEEN.get("hung") and len(SEEN.get("steps", [])) == 3)
    await asyncio.sleep(0.2)  # the other two have handed in their results
    await now(hq, t, "make it in Go")
    await hq.wait_agent_replies(t, 1)
    plan = hq.jobs()[0].plan
    assert [s["n"] for s in plan["steps"]] == [1, 2, 3, 4, 5]
    assert [s["status"] for s in plan["steps"]] == ["done", "replaced", "done", "done", "done"]


@pytest.mark.parametrize("model, steps", [("now-reply-keep", 3), ("now-reply-go", 5)])
async def test_interrupting_the_reply_can_still_add_steps(hq, planning_on, model, steps):  # noqa: F811
    t = await begin(hq, model)
    await until(lambda: "reply" in SEEN.get("hung", []))
    await now(hq, t, "now port it, in Go")
    assert await hq.wait_agent_replies(t, 1) == ["All done."]
    plan = hq.jobs()[0].plan
    assert len(plan["steps"]) == steps and plan["status"] == "done"
    assert "now port it, in Go" in SEEN["final"][-1]
    assert (steering.NOW_NOTE in SEEN["final"][-1]) == (steps == 3)  # went on writing, or wrote a new one


# --------------------------------------------------------------------------- waiting on others


async def waiting_on_scarlett(hq, model: str, **kw) -> str:
    await hq.start_worker(**kw)
    w = await hq.agent(name="Scarlett", description="Digs", model="fake:digger")
    b = await hq.agent(name="Duke", description="Lead", model=f"fake:{model}", delegates=[w["id"]])
    t = await hq.thread(b["id"])
    await hq.say(t["id"], "dig something up")
    await until(lambda: DIG["started"] == 1)
    return t["id"]


def replies(hq, t) -> list[str]:
    return [m.content for m in hq.messages(t) if m.role == Role.agent]


@pytest.mark.parametrize("slots", [4, 2])
async def test_the_delegate_keeps_working_and_reports_back(hq, slots):
    t = await waiting_on_scarlett(hq, "lead-replies", concurrency=slots)
    await now(hq, t, "are you there?")
    await until(lambda: replies(hq, t) == ["Answering you now."])
    assert "Scarlett is still working on this in the background" in SEEN["left"][0]
    task = next(j for j in hq.jobs() if j.kind == JobKind.task)
    assert task.status == JobStatus.running and DIG["started"] == 1  # never touched
    DIG["go"].set()
    assert await hq.wait_agent_replies(t, 2) == ["Answering you now.", "Scarlett reported back."]
    assert len(SEEN["reports"]) == 1 and "Dug it up" in SEEN["reports"][0]


async def test_a_worker_with_one_slot_answers_while_the_delegate_has_it(hq):
    t = await waiting_on_scarlett(hq, "lead-replies", concurrency=1)
    await now(hq, t, "are you there?")
    await until(lambda: replies(hq, t) == ["Answering you now."])
    DIG["go"].set()
    assert len(await hq.wait_agent_replies(t, 2)) == 2
    await asyncio.sleep(0.3)
    assert hq.workers[0].sem._value == 0 or hq.workers[0].sem._value == 1  # one slot, never two


async def test_it_can_wait_for_the_delegate_after_all(hq):
    t = await waiting_on_scarlett(hq, "lead-waits")
    await now(hq, t, "take your time")
    await until(lambda: SEEN.get("left"))
    await asyncio.sleep(0.3)
    DIG["go"].set()
    assert await hq.wait_agent_replies(t, 1) == ["Answering you now."]
    assert SEEN["after"][0]["summary"] == "Dug it up"
    await asyncio.sleep(0.5)
    assert "reports" not in SEEN and len(hq.jobs()) == 2  # it has the result: not told twice


async def test_it_can_stop_the_delegate(hq):
    t = await waiting_on_scarlett(hq, "lead-stops")
    await now(hq, t, "forget it")
    assert await hq.wait_agent_replies(t, 1) == ["Answering you now."]
    task = next(j for j in hq.jobs() if j.kind == JobKind.task)
    assert task.status == JobStatus.failed and task.error == "Stopped by you."
    assert next(j for j in hq.jobs() if j.kind == JobKind.turn).status == JobStatus.done
    await asyncio.sleep(0.4)
    assert len(hq.jobs()) == 2


async def test_an_approval_it_was_waiting_for_is_withdrawn(hq, monkeypatch):
    from app.runtime import RunDeps

    monkeypatch.setattr(steering, "waiting", lambda *a, **k: True)
    from app.config import reload_settings
    reload_settings()
    a = await hq.agent(name="Duke", model="fake:echo")
    t = await hq.thread(a["id"])
    w = interrupt.Watcher(hq.broker, "j1")
    watching = asyncio.create_task(w.watch())
    asking = asyncio.create_task(w.run(hq.runtime.ask_approval(
        RunDeps(thread_id=t["id"], agent_id=a["id"]), "s1", "lab", "restart_vm", {"name": "web"}), []))

    def status():
        with db.session() as s:
            from sqlmodel import select
            return [r.status for r in s.exec(select(ToolApproval)).all()]
    await until(lambda: status() == ["pending"])
    await hq.broker.request_interrupt("j1")
    with pytest.raises(interrupt.Interrupted):
        await asyncio.wait_for(asking, 5)
    watching.cancel()
    assert status() == ["expired"]


# --------------------------------------------------------------------------- how the plan changes


ADDS_README = """BRIEF: The game, with a README, in Go.
1. CONTINUE 1
2. Write the parser | parser.py
3. Write the README | how to play"""
SIDE_BY_SIDE = """BRIEF: Both, in Go.
1. CONTINUE 1 | after: none
2. Look into the cyber side | advisories | after: none
3. Put it together | both | after: 1, 2"""
SCRIPTS["now-adds"] = planner(ADDS_README)
SCRIPTS["now-beside"] = planner(SIDE_BY_SIDE)


def said(hq, t) -> list[str]:
    return [m.content for m in hq.messages(t) if (m.meta or {}).get("kind") == "next_actions_changed"]


async def test_an_interrupted_step_goes_on_while_others_change(hq, planning_on):  # noqa: F811
    """2026-12-17: "make a README" replaced the step it interrupted, which then started over."""
    t = await begin(hq, "now-adds")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "add a README, in Go")
    await hq.wait_agent_replies(t, 1)
    plan = hq.jobs()[0].plan
    assert statuses(plan) == [("Write the room map", "done"), ("Write the parser", "done"), ("Write the README", "done")]
    assert "CONTINUE 1" in SEEN["weighed"][0]  # it's told how
    before, after = [s for s in SEEN["steps"] if s[0] == 1]
    assert before[2] == after[2] == 1  # from its transcript: the note it made wasn't made again
    assert "add a README" in after[1] and "still on this step, 1. Write the room map" in after[1]
    assert said(hq, t) == ["Hi-Tech adjusted the plan after your message: now 3 next actions, 3 still to do."]


async def test_the_chat_says_when_a_step_was_replaced(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-go")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "make it in Go")
    await hq.wait_agent_replies(t, 1)
    assert said(hq, t) == ["Hi-Tech adjusted the plan after your message: now 2 next actions, 2 still to do. "
                           "The interrupted one was replaced."]


async def test_the_chat_says_when_the_plan_ends(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-stop")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "never mind")
    await hq.wait_agent_replies(t, 1)
    assert said(hq, t) == ["Hi-Tech ended the plan after your message: called off"]


async def test_a_plan_that_stands_isnt_announced(hq, planning_on):  # noqa: F811
    t = await begin(hq, "now-keep")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "still in Go")
    await hq.wait_agent_replies(t, 1)
    assert said(hq, t) == []


async def test_replanned_steps_can_run_side_by_side(hq, planning_on):  # noqa: F811
    """2026-12-17: research you asked for mid-request waited for a step that was itself only
    waiting for a delegate."""
    t = await begin(hq, "now-beside")
    await until(lambda: SEEN.get("hung"))
    await now(hq, t, "also the cyber side, in Go")
    await hq.wait_agent_replies(t, 1)
    plan = hq.jobs()[0].plan
    assert [(s["n"], s.get("after")) for s in plan["steps"]] == [(1, []), (2, []), (3, [1, 2])]
    one, two, _ = plan["steps"]
    assert two["started_at"] < one["finished_at"] and one["started_at"] < two["finished_at"]


async def test_replans_only_offer_side_by_side_where_it_can_happen(hq, planning_on, monkeypatch):  # noqa: F811
    from app.runtime import RunDeps, Runtime, load_agent

    a = await hq.agent(name="Hi-Tech", model="fake:echo")
    t = await hq.thread(a["id"])
    rules = []

    async def ask(self, agent, text, *rest):
        rules.append(text)
        return "KEEP"
    monkeypatch.setattr(Runtime, "_ask_planner", ask)
    plan = {"brief": "b", "job_id": "j", "steps": [{"n": 1, "title": "Map", "details": "", "status": "failed"}]}
    deps = RunDeps(thread_id=t["id"], agent_id=a["id"])
    for width in (4, 1):
        monkeypatch.setattr(Runtime, "_step_width", lambda *_a, width=width: width)
        await hq.runtime._revise_plan(load_agent(a["id"]), plan, plan["steps"][0], deps)
        await hq.runtime._revise_plan(load_agent(a["id"]), plan, None, deps, asked="make it in Go")
    assert ["| after: none" in r for r in rules] == [True, True, False, False]


def _plan(*steps) -> dict:
    return {"revisions": 0, "steps": [{"n": i, "title": t, "details": f"do {t}", "status": st, "summary": "", **kw}
                                      for i, (t, st, kw) in enumerate(steps, 1)]}


def test_the_numbers_in_a_replan_follow_the_steps():
    plan = _plan(("A", "done", {}), ("B", "replaced", {}), ("C", "done", {}), ("D", "pending", {"after": [1]}))
    steps = nextactions.resolve(plan, [
        {"title": "CONTINUE 1", "details": ""},                    # finished already: dropped
        {"title": "New", "details": "x", "after": []},
        {"title": "Continue step 4", "details": "log it too", "after": [2]},
        {"title": "Last", "details": "y", "after": [1, 2, 3]}])
    nextactions.replace_remaining(plan, steps, asked=True)
    assert [(s["n"], s["title"], s.get("after")) for s in plan["steps"][3:]] == [
        (4, "New", [2, 3]), (5, "D", [4]), (6, "Last", [4, 5])]  # what B did still reaches New
    assert plan["steps"][4]["details"] == "do D\nAlso: log it too"
    assert [s["n"] for s in nextactions.ready_steps(plan, 4)] == [4]


def test_continue_is_read_however_it_is_put():
    for title, details, extra in (("CONTINUE 1", "", ""), ("Continue", "", ""), ("CONTINUE step 1", "do A", ""),
                                  ("CONTINUE 1", "A", ""), ("CONTINUE 1", "A: and log it", "and log it"), ("CONTINUE 1", "add a log", "add a log")):
        plan = _plan(("A", "pending", {"cut": "half"}), ("B", "pending", {}))
        got, = nextactions.resolve(plan, [{"title": title, "details": details}])
        assert got["goes_on"] is plan["steps"][0] and got["extra"] == extra, title
    plan = _plan(("A", "pending", {"cut": "half"}))
    assert "goes_on" not in nextactions.resolve(plan, [{"title": "Continue the port", "details": ""}])[0]


def test_what_the_chat_says_about_a_changed_plan():
    plan = _plan(("A", "done", {}), ("B", "replaced", {}), ("C", "pending", {}))
    assert nextactions.change_note("Duke", plan, "after step 1, A, ended partial") == (
        "Duke adjusted the plan after step 1, A, ended partial: now 2 next actions, 1 still to do.")
    assert len(nextactions.active(plan)) == 2


def test_a_replaced_step_doesnt_count_against_the_plan():
    def steps(*st):
        return {"steps": [{"status": s} for s in st]}
    assert nextactions.outcome(steps("replaced", "done")) == "done"
    assert nextactions.outcome(steps("replaced", "done", "failed")) == "partial"


# --------------------------------------------------------------------------- the trace


async def test_the_wait_counts_from_when_send_now_was_pressed(hq):
    """Seen 2026-12-17: a trace said a message had waited 26 seconds, with no way to tell that
    Send now was only pressed at the end of them."""
    from datetime import timedelta

    from app import db, steering
    from app.models import Job, SteeringMessage

    job = Job(origin_thread_id="t", assignee_agent_id="a", task="x")
    later = steering.add(job, message_id="m1", text="hi", meta={})
    assert later.now_at is None
    with db.session() as s:
        row = s.get(SteeringMessage, later.id)
        row.created_at -= timedelta(seconds=20)
        s.add(row)
        s.commit()
    row = steering.hurry("m1")
    assert row.now and 19 < (row.now_at - row.created_at).total_seconds() < 25
    assert steering.hurry("m1").now_at == row.now_at  # pressed twice: the first counts
    at_once = steering.add(job, message_id="m2", text="hi", meta={}, now=True)
    assert at_once.now_at is not None


def test_the_trace_gives_both_waits():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from app import telemetry

    out, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(out))
    real, telemetry.trace.get_tracer = telemetry.trace.get_tracer, provider.get_tracer
    try:
        telemetry.message_span("Scarlett", "hi", 1, 26.2, interrupted=True, now_waited_s=0.4)
        telemetry.message_span("Scarlett", "hi", 2, 5.0)
    finally:
        telemetry.trace.get_tracer = real
    pressed, waited = (s.attributes for s in out.get_finished_spans())
    assert pressed["agent_hq.send_now_waited_s"] == 0.4 and pressed["agent_hq.message_waited_s"] == 26.2
    assert "0.4s after Send now was pressed (26.2s after the message was sent)" in pressed["output.value"]
    assert "agent_hq.send_now_waited_s" not in waited
