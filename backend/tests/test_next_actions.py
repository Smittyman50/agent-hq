"""Next actions: a request broken into steps, each worked as its own focused run, with the
plan in Valkey and shown live (app/nextactions.py, Runtime.run_with_plan)."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest
from pydantic_ai import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models.function import AgentInfo

from app import db, nextactions
from app.config import reload_settings, settings
from app.context import without_turn_context
from app.models import Role

from .conftest import SCRIPTS, _instructions, _last_prompt

SEEN: dict[str, list] = {}

PLAN = """<think>three parts</think>
BRIEF: Build a small Zork-style text adventure in Python.
ASKS:
a. A text based game
b. Inspired by Zork
1. Write the room map | rooms.py with five rooms and their exits. Done when: it imports | covers: b
2. Write the parser | parser.py: go, look, take, inventory. Done when: its tests pass | covers: a
3. Test the game | fix what breaks. Done when: a scripted playthrough reaches the end | covers: a, b"""


def _user_prompts(messages: list[ModelMessage]) -> int:
    return sum(1 for m in messages if isinstance(m, ModelRequest)
               for p in m.parts if isinstance(p, UserPromptPart))


def _first_prompt(messages: list[ModelMessage]) -> str:
    for m in messages:
        for p in getattr(m, "parts", []):
            if p.part_kind == "user-prompt":
                c = without_turn_context(p.content)
                return c if isinstance(c, str) else str(c)
    return ""


def _result(info: AgentInfo, status: str, summary: str, details: str = "",
            sources: list[dict] | None = None) -> ModelResponse:
    args = {"status": status, "summary": summary, "details": details}
    if sources is not None:
        args["sources"] = sources
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])


def _step_sources(n: int) -> list[dict]:
    # Long enough that the old 900-character clip on step results would have cut it.
    return [{"url": f"https://news.example/{n}/" + "a" * 1000, "title": f"Story {n}",
             "date_shown": f"Dec {n}, 2026", "supports": f"fact {n}"}]


def planner_script(fail_step: int | None = None, revise: str = "KEEP", sources: bool = False):
    """Plans three steps; each step makes three requests (two notes, then its result), so a
    run limited to five requests could never do all three in one go."""
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        rules = _instructions(messages)
        prompt = _last_prompt(messages)
        first = _first_prompt(messages)
        if first.startswith("[Next actions: step"):
            prompt = first  # a budget note near the request limit comes in as a later prompt
        if rules.startswith("You plan next actions for"):
            SEEN.setdefault("planned", []).append(prompt)
            SEEN.setdefault("plan_rules", []).append(rules)
            return ModelResponse(parts=[TextPart(PLAN)])
        if rules.startswith("You keep the plan of next actions"):
            SEEN.setdefault("revised", []).append(prompt)
            return ModelResponse(parts=[TextPart(revise)])
        if prompt.startswith("[Next actions: step"):
            n = int(prompt.split("step ", 1)[1].split(" ", 1)[0])
            SEEN.setdefault("steps", []).append({"n": n, "prompts": _user_prompts(messages),
                                                 "text": prompt, "rules": rules})
            notes = [p for m in messages if isinstance(m, ModelRequest) for p in m.parts
                     if getattr(p, "tool_name", None) == "note" and p.part_kind == "tool-return"]
            if len(notes) < 2:
                return ModelResponse(parts=[ToolCallPart("note", {"text": f"step {n} note {len(notes) + 1}"})])
            if n == fail_step:
                return _result(info, "failed", f"Step {n} could not finish")
            return _result(info, "done", f"Did step {n}", f"left by step {n}",
                           _step_sources(n) if sources else None)
        if "[You worked through this request as next actions" in prompt:
            SEEN.setdefault("final", []).append(prompt)
            if info.output_tools:
                return _result(info, "done", "Game built", "")
            return ModelResponse(parts=[TextPart("Your game is ready.")])
        SEEN.setdefault("direct", []).append(prompt)
        if info.output_tools:
            return _result(info, "done", "Did it directly")
        return ModelResponse(parts=[TextPart("Done directly.")])
    fn.plans = True
    return fn


def delegating_planner(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Plans three steps and, in step 1, delegates a list of page checks to its team."""
    rules = _instructions(messages)
    first = _first_prompt(messages)
    if rules.startswith("You plan next actions for"):
        SEEN.setdefault("plan_rules", []).append(rules)
        return ModelResponse(parts=[TextPart(PLAN)])
    returns = [p for m in messages if isinstance(m, ModelRequest) for p in m.parts
               if p.part_kind == "tool-return"]
    if first.startswith("[Next actions: step 1 ") and not returns:
        team = re.findall(r"^- ([^:]+):", rules.partition("Team members you can delegate to:")[2], re.M)
        return ModelResponse(parts=[ToolCallPart("delegate", {
            "agent_name": team[0], "task": "Open these three pages and report the date each shows: a, b, c"})])
    if first.startswith("[Next actions: step"):
        return _result(info, "done", "Did a step")
    if info.output_tools:
        return _result(info, "done", "All checked")
    return ModelResponse(parts=[TextPart("All checked.")])


delegating_planner.plans = True


PARALLEL_PLAN = """BRIEF: Check three hosts.
1. Check alpha | ping alpha and note the time | after: none
2. Check beta | ping beta and note the time | after: none
3. Check gamma | ping gamma and note the time | after: none
4. Compare | compare the three times | after: 1, 2, 3"""


async def parallel_planner(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Plans three independent checks and a comparison that needs them; each check takes a
    moment, so checks that run side by side overlap."""
    rules = _instructions(messages)
    first = _first_prompt(messages)
    if rules.startswith("You plan next actions for"):
        SEEN.setdefault("plan_rules", []).append(rules)
        return ModelResponse(parts=[TextPart(PARALLEL_PLAN)])
    if first.startswith("[Next actions: step"):
        n = int(first.split("step ", 1)[1].split(" ", 1)[0])
        SEEN.setdefault("step_texts", {})[n] = first
        SEEN["running"] = SEEN.get("running", 0) + 1
        SEEN["max_running"] = max(SEEN.get("max_running", 0), SEEN["running"])
        await asyncio.sleep(0.3)
        SEEN["running"] -= 1
        SEEN.setdefault("order", []).append(n)
        return _result(info, "done", f"Checked {n}", f"time {n}")
    if info.output_tools:
        return _result(info, "done", "Compared")
    return ModelResponse(parts=[TextPart("Compared.")])


parallel_planner.plans = True


def note_taker(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """A delegate that keeps one note per task and records the task it was given."""
    first = _first_prompt(messages)
    if _instructions(messages).startswith("You plan next actions for"):
        return ModelResponse(parts=[TextPart("DIRECT")])
    returns = [p for m in messages if isinstance(m, ModelRequest) for p in m.parts if p.part_kind == "tool-return"]
    if not returns:
        SEEN.setdefault("tasks", []).append(first)
        return ModelResponse(parts=[ToolCallPart("note", {"text": "Dragos, Dec 9 2026, https://example.com/dragos"})])
    return _result(info, "done", "Noted it")


note_taker.plans = True


def big_step(answer: str, plan: str = PLAN):
    """Goes round in circles on step 2 until it's split, or started fresh; no workbench needed."""
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        rules, first = _instructions(messages), _first_prompt(messages)
        if rules.startswith("You plan next actions for"):
            SEEN.setdefault("planned", []).append(first)
            return ModelResponse(parts=[TextPart(plan if "Fix this first" not in first else PLAN)])
        if "looking back over your own work" in rules:
            return ModelResponse(parts=[TextPart("FACT: go and look work (parser.py:3)\nNEXT: write take")])
        if "Reply WHOLE" in rules:
            SEEN.setdefault("split", []).append(first)
            return ModelResponse(parts=[TextPart(answer)])
        if first.startswith("[Next actions: step"):
            now = first.rsplit("Your step now: ", 1)[1]
            if "Write the parser" in now and "starting fresh" not in first:
                return ModelResponse(parts=[ToolCallPart("job_status", {"job_id": f"j{len(messages)}"})])
            SEEN.setdefault("worked", []).append(first)
            return _result(info, "done", "Did " + now.split(". ", 1)[1].splitlines()[0])
        return ModelResponse(parts=[TextPart("Your game is ready.")])
    fn.plans = True
    return fn


SCRIPTS.update({
    "step-partial": lambda messages, info: (
        _result(info, "partial", "Most of it; the look is for step 3") if _first_prompt(messages).startswith("[Next actions: step")
        else ModelResponse(parts=[TextPart("fallback")])),
    "big-step": big_step("1. Take and drop | parser.py. Done when: its test passes\n"
                         "2. Inventory | parser.py. Done when: it lists what you hold"),
    "big-step-whole": big_step("WHOLE"),
    "vague-plan": big_step("WHOLE", plan="BRIEF: b\n1. Map | rooms.py\n2. Everything else | all of it"),
    "planner-parallel": parallel_planner,
    "note-taker": note_taker,
    "planner-delegator": delegating_planner,
    "planner": planner_script(),
    "planner-fails": planner_script(fail_step=2, revise="1. Fix the parser | rewrite parser.py\n2. Test the game | run it"),
    "planner-stops": planner_script(fail_step=1, revise="STOP the map is needed for everything else"),
    # Steps report sources; the final result drops them all (the backstop puts them back).
    "planner-sources": planner_script(sources=True),
})


@pytest.fixture
def planning_on(monkeypatch):
    monkeypatch.setenv("AHQ_NEXT_ACTIONS", "1")
    reload_settings()
    SEEN.clear()
    yield
    monkeypatch.setenv("AHQ_NEXT_ACTIONS", "0")
    reload_settings()


# --------------------------------------------------------------------------- parsing

def test_parse_a_plan():
    d = nextactions.parse(PLAN)
    assert d["brief"] == "Build a small Zork-style text adventure in Python."
    assert [s["title"] for s in d["steps"]] == ["Write the room map", "Write the parser", "Test the game"]
    assert d["steps"][1]["details"] == "parser.py: go, look, take, inventory. Done when: its tests pass"
    assert d["asks"] == [{"id": "a", "text": "A text based game"}, {"id": "b", "text": "Inspired by Zork"}]
    assert [s["covers"] for s in d["steps"]] == [["b"], ["a"], ["a", "b"]]


def test_direct_and_unusable_answers_run_as_one_run():
    assert nextactions.parse("DIRECT") is None
    assert nextactions.parse("**Direct.**") is None
    assert nextactions.parse("<think>hmm</think>\nDIRECT") is None
    assert nextactions.parse("Sure! I'd just answer that.") is None
    assert nextactions.parse("BRIEF: x\n1. Only one step | do it") is None  # one step = one run


def test_parse_tolerates_small_model_formatting():
    d = nextactions.parse("BRIEF: b\n**1.** Find the feeds: list them\nStep 2) Read each one — note the news\n"
                          "   and keep the links\n- 3: Summarise")
    assert [s["title"] for s in d["steps"]] == ["Find the feeds", "Read each one", "Summarise"]
    assert d["steps"][1]["details"] == "note the news and keep the links"


def test_parse_caps_the_steps():
    text = "BRIEF: b\n" + "\n".join(f"{i}. Step {i} | do {i}" for i in range(1, 15))
    steps = nextactions.parse(text, max_steps=8)["steps"]
    assert len(steps) == 8
    # The last one takes on the rest, rather than the work being dropped without a word.
    assert steps[7]["details"].startswith("do 8 Then: Step 9. do 9") and steps[7]["details"].endswith("do 14")


# --------------------------------------------------------------------------- steps of a workable size

def test_every_planner_prompt_says_how_big_a_step_is():
    size = " ".join(nextactions.SIZE_RULE.split())
    for rules in (nextactions.PLAN_RULES, nextactions.REVISE_RULES, nextactions.MESSAGE_RULES,
                  nextactions.SPLIT_RULES):
        assert size in " ".join(rules.split()) and "Done when:" in rules
        nextactions.rules_for(rules, parallel=False, name="A", max_steps=8, direct_rule="", requests=1, why="x")
    assert "each step starts afresh" in size and "one step however long the list" in size  # nor too small


def test_a_plan_that_doesnt_say_when_its_done_is_sent_back():
    assert nextactions.review(PLAN) == "" and nextactions.review("DIRECT") == ""
    # 2026-12-19: no check on the step that took 2.5 hours.
    wrong = nextactions.review("BRIEF: b\n1. Fix the keys | find out why; done when all four work\n"
                               "2. Rebuild rendering | Pac-Man, ghosts, pellets, fruit and walls\n3. Build it | cargo build")
    assert 'No "Done when:" in steps 2, 3.' in wrong and "2. Rebuild rendering" in wrong
    many = "BRIEF: b\nASKS:\na. all of it\n" + "\n".join(f"{i}. S{i} | x. Done when: y" for i in range(1, 11))
    assert "10 steps, and at most 8 fit" in nextactions.review(many, 8)


REPORT = """BRIEF: Compare three backup tools, readable by a manager on one page.
ASKS:
a. Compare three backup tools on price and restore speed
b. Short enough for one page
c. Easy to follow for a manager
1. Gather prices | from the vendors. Done when: each price has its source | covers: a | after: none
2. Gather restore speeds | from tests. Done when: each figure has its source | after: none | covers: a
3. Write the comparison | in plain words. Done when: it fits one page | covers: b"""


def test_every_point_of_the_request_has_to_be_covered():
    """2026-12-19: how it should look was in the brief and in no step, and the user had to ask
    again. Any kind of work: here it's who has to understand a report."""
    wrong = nextactions.review(REPORT)
    assert "No step covers c (Easy to follow for a manager)" in wrong and "Done when" not in wrong.split("Fix this first:")[1]
    good = REPORT.replace("covers: b", "covers: b, c")
    assert nextactions.review(good) == ""
    assert "No ASKS list" in nextactions.review("\n".join(x for x in good.splitlines() if x[:2] not in ("AS", "a.", "b.", "c.")))
    d = nextactions.parse(good)
    assert [s["after"] for s in d["steps"][:2]] == [[], []] and d["steps"][1]["covers"] == ["a"]  # in either order
    assert d["steps"][0]["details"] == "from the vendors. Done when: each price has its source"


def test_the_points_reach_the_step_the_replan_and_the_reply():
    job = SimpleNamespace(id="j", origin_thread_id="t", parent_job_id=None, kind="turn")
    plan = nextactions.new_plan(job=job, agent=SimpleNamespace(id="a", name="A"), depth=0,
                                draft=nextactions.parse(REPORT.replace("covers: b", "covers: b, c")))
    text = nextactions.step_prompt(plan, plan["steps"][2], "compare them")
    assert "has to meet: Short enough for one page; Easy to follow for a manager" in text
    assert "has to meet" not in nextactions.recall_text(text)
    assert "still has to cover every point" in nextactions.revise_prompt(plan, plan["steps"][0])
    for s in plan["steps"]:
        s["status"] = "done"
    final = nextactions.final_prompt("compare them", plan, worker=False)
    assert "c. Easy to follow for a manager" in final and "No finished step covers" not in final
    nextactions.replace_remaining(plan, [])
    plan["steps"][2]["status"] = "failed"
    assert "No finished step covers: Short enough for one page; Easy to follow for a manager." in nextactions.final_prompt(
        "compare them", plan, worker=False)


def _step(n, status="pending", **kw):
    return {"n": n, "title": f"S{n}", "details": f"do {n}", "status": status, "summary": "", "started_at": None,
            "finished_at": None, **kw}


def test_a_split_step_gives_way_to_smaller_ones():
    plan = {"brief": "b", "job_id": "j", "revisions": 0, "steps": [
        _step(1, "done"), _step(2, "running"), _step(3), _step(4, after=[1]), _step(5, after=[2, 4])]}
    pieces = nextactions.parse_split("1. Player | draw it. Done when: seen\n2. Ghosts | draw them. Done when: seen")
    step = plan["steps"][1]
    assert nextactions.may_split(plan, step)
    nextactions.split_step(plan, step, nextactions.Split(pieces, 122, "yellow is 255,255,0"))
    s = plan["steps"]
    assert [(x["n"], x["title"]) for x in s] == [(1, "S1"), (2, "S2"), (3, "Player"), (4, "Ghosts"), (5, "S3"),
                                                 (6, "S4"), (7, "S5")]
    assert s[1]["status"] == "replaced" and "split into steps 3 to 4" in s[1]["summary"]
    assert [nextactions.needs(x) for x in s[2:]] == [[1, 2], [1, 2, 3], [3, 4], [1], [3, 4, 6]]
    assert not nextactions.may_split(plan, s[2])  # a piece isn't split again
    for piece in s[2:4]:
        assert "yellow is 255,255,0" in nextactions.step_prompt(plan, piece, "draw the game")
    for x in s:
        x["status"] = "replaced" if x is s[1] else "done"
    assert nextactions.outcome(plan) == "done"


def test_steps_split_off_dont_use_up_the_plans_room(monkeypatch):
    monkeypatch.setattr(settings, "plan_max_steps", 8)
    plan = {"brief": "b", "job_id": "j", "revisions": 0, "steps": [_step(1, "running"), *(_step(n) for n in range(2, 9))]}
    nextactions.split_step(plan, plan["steps"][0], nextactions.Split([{"title": t, "details": ""} for t in "abc"], 9, "f"))
    for s in plan["steps"][1:4]:
        s["status"] = "done"
    nextactions.replace_remaining(plan, [{"title": f"new{i}", "details": ""} for i in range(7)])
    assert [s["title"] for s in plan["steps"]][-1] == "new6"  # all seven fit


def test_whole_or_smaller_steps():
    assert nextactions.parse_split("WHOLE") is None and nextactions.parse_split("no idea") is None
    assert len(nextactions.parse_split("1. Only this is left | x. Done when: y")) == 1


def test_only_a_real_change_to_the_plan_counts():
    ask = nextactions.asks_for_change
    assert not ask("**PLAN:** unchanged — 3 steps as planned; prototype is built, next step is Test and fix.")
    for same in ("PLAN: no change", "PLAN: No changes needed.", "PLAN: as planned", "PLAN: the same",
                 "PLAN: remains unchanged", "Built it.", "**PLAN:** still fits"):
        assert not ask(same), same
    for new in ("PLAN: step 3 isn't needed, the launcher is built in", "**PLAN:** add a step for the config",
                "PLAN: unchanged, except step 3 needs the new file name", "PLAN: no changes\nPLAN: drop step 2"):
        assert ask(new), new


def test_a_revision_may_restate_the_request():
    got = nextactions.parse_revision("BRIEF: The game, in Go.\n1. Port it | all of it\n2. Test it | play it")
    assert got["brief"] == "The game, in Go." and [s["title"] for s in got["steps"]] == ["Port it", "Test it"]
    assert nextactions.parse_revision("1. Port it | all of it")["brief"] == ""


def test_the_reviser_sees_the_remaining_steps_whole():
    plan = {"brief": "b", "steps": [{"n": 1, "title": "Map", "details": "rooms.py", "status": "failed", "summary": "x"},
                                    {"n": 2, "title": "Parser", "details": "parser.py: go, look", "status": "pending"}]}
    text = nextactions.revise_prompt(plan, plan["steps"][0])
    assert "The remaining steps in full:\n2. Parser | parser.py: go, look" in text


def test_parse_revision():
    assert nextactions.parse_revision("KEEP") == {"keep": True}
    assert nextactions.parse_revision("Keep going, looks fine") == {"keep": True}
    assert nextactions.parse_revision("STOP: the API is down") == {"stop": "the API is down"}
    assert nextactions.parse_revision("1. Retry with the mirror | use mirror.example")["steps"][0]["title"] == "Retry with the mirror"
    assert nextactions.parse_revision("no idea") == {"keep": True}


def _job(kind="turn", meta=None, **kw):
    return SimpleNamespace(kind=kind, meta={**(meta or {}), **kw})


def test_which_runs_may_plan(planning_on):
    agent = SimpleNamespace(next_actions="auto", is_subagent=False)
    big = "build me a small text adventure game"
    assert nextactions.wants_plan(agent, _job(message_id="m1"), big)
    assert nextactions.wants_plan(agent, _job(meta={"kind": "schedule"}), big)
    assert nextactions.wants_plan(agent, _job("task"), big)
    assert not nextactions.wants_plan(agent, _job(message_id="m1"), "yes thanks")  # too short
    assert not nextactions.wants_plan(agent, _job(), big)  # a report or decision, not your message
    for kind in ("goal", "mqtt", "webhook"):
        assert not nextactions.wants_plan(agent, _job(meta={"message_id": "m1", "kind": kind}), big)
    assert not nextactions.wants_plan(agent, _job(message_id="m1", everyone=True), big)
    assert not nextactions.wants_plan(agent, _job("task", goal_action="a1"), big)
    assert not nextactions.wants_plan(agent, None, big)
    assert not nextactions.wants_plan(agent, _job(message_id="m1"), big, replay=object())
    assert not nextactions.wants_plan(SimpleNamespace(next_actions="off", is_subagent=False), _job(message_id="m1"), big)
    assert not nextactions.wants_plan(SimpleNamespace(next_actions="auto", is_subagent=True), _job("task"), big)
    always = SimpleNamespace(next_actions="always", is_subagent=False)
    assert nextactions.wants_plan(always, _job(message_id="m1"), "fix it")
    settings.next_actions_enabled = False
    assert not nextactions.wants_plan(agent, _job(message_id="m1"), big)


# --------------------------------------------------------------------------- running

async def test_a_request_is_worked_as_next_actions(hq, planning_on):
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model="fake:planner", max_requests=5)
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Your game is ready."]
    # Each step is its own run with a fresh request budget: 9 requests in all, under a
    # five-request limit, each step starting from just its own prompt (no chat history).
    assert [s["n"] for s in SEEN["steps"]] == [1, 1, 1, 2, 2, 2, 3, 3, 3]
    firsts = [s for i, s in enumerate(SEEN["steps"]) if i % 3 == 0]
    assert [s["prompts"] for s in firsts] == [1, 1, 1]
    assert "You're working through a request as next actions" in SEEN["steps"][0]["rules"]
    third = next(s["text"] for s in SEEN["steps"] if s["n"] == 3)
    assert "1. [done] Write the room map" in third and "Result: Did step 1" in third
    assert "3. [now] Test the game" in third and "left by step 2" in third
    # The reply is written from the results.
    assert "2. [done] Write the parser: Did step 2" in SEEN["final"][0]
    assert "direct" not in SEEN
    # The plan, in Valkey only, kept for the scratch-pad time once done.
    job = hq.jobs()[-1]
    r = hq.runtime.broker.r
    plan = await nextactions.load(r, job.id)
    assert plan["status"] == "done" and plan["agent"] == "Hi-Tech" and plan["depth"] == 0
    assert [s["status"] for s in plan["steps"]] == ["done", "done", "done"]
    assert 0 < await r.ttl(f"ahq:plan:{job.id}") <= settings.pad_ttl_hours * 3600
    # All the steps' notes on the one scratch pad.
    assert len(await r.lrange(f"ahq:pad:{job.id}", 0, -1)) == 6
    # The panel's endpoint and the note in the chat.
    got = (await hq.http.get(f"/api/threads/{t['id']}/plans")).json()
    assert [p["job_id"] for p in got] == [job.id]
    # Kept on the job row too, so the panel still has it once Valkey's copy expires.
    kept = hq.jobs()[-1].plan
    assert kept["status"] == "done" and [s["title"] for s in kept["steps"]] == [
        s["title"] for s in plan["steps"]]
    await r.delete(f"ahq:plan:{job.id}", f"ahq:plans:{t['id']}")
    got = (await hq.http.get(f"/api/threads/{t['id']}/plans")).json()
    assert [(p["job_id"], p["status"]) for p in got] == [(job.id, "done")]
    assert any(m.role == Role.event and (m.meta or {}).get("kind") == "next_actions"
               and "3 next actions" in m.content for m in hq.messages(t["id"]))


async def test_the_fallbacks_work_isnt_done_over_by_the_weaker_model(hq, planning_on):
    """2026-12-19: the fallback handed in "partial", and the local model did the step again, for 25 minutes."""
    model = _leveled_model()
    await hq.start_worker()
    a = await hq.agent(name="Ops", model=model, thinking="medium", fallback_model="fake:step-partial")
    t = await hq.thread(a["id"])
    SEEN["break_on"] = 2
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    kinds = [(m.meta or {}).get("kind") for m in hq.messages(t["id"])]
    assert "model_fallback" in kinds and "step_harder" not in kinds
    assert [lv for who, lv in SEEN["levels"] if who == "step 2"] == ["medium"]


async def run_big_step(hq, model: str):
    await hq.start_worker()
    w = await hq.agent(name="Helper", description="x", model="fake:worker")
    a = await hq.agent(name="Researcher", model=f"fake:{model}", delegates=[w["id"]], fresh_start=6,
                       fallback_model="fake:worker")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Your game is ready."]
    events = [((m.meta or {}).get("kind"), m.content) for m in hq.messages(t["id"]) if m.role == Role.event]
    assert not [k for k, _ in events if k == "model_fallback"]
    return hq.jobs()[-1].plan, events


async def test_a_step_thats_too_big_is_split(hq, planning_on):
    """2026-12-19: it started over whole, twice, for 2.5 hours. Any agent, workbench or not."""
    plan, events = await run_big_step(hq, "big-step")
    assert [(s["title"], s["status"]) for s in plan["steps"]] == [
        ("Write the room map", "done"), ("Write the parser", "replaced"), ("Take and drop", "done"),
        ("Inventory", "done"), ("Test the game", "done")]
    assert plan["status"] == "done" and plan["revisions"] == 0 and len(SEEN["split"]) == 1
    assert "go and look work" in SEEN["split"][0]
    assert all("go and look work (parser.py:3)" in p for p in SEEN["worked"][1:3])  # both get what it found
    assert any("Write the parser, was too big for one run: now 4 next actions, 3 still to do" in c for _, c in events)


async def test_one_hard_problem_stays_whole_and_starts_fresh(hq, planning_on):
    plan, _ = await run_big_step(hq, "big-step-whole")
    assert [s["status"] for s in plan["steps"]] == ["done", "done", "done"]
    assert len(SEEN["split"]) == 1 and "starting fresh" in SEEN["worked"][1]


async def test_a_vague_plan_goes_back_once(hq, planning_on):
    plan, _ = await run_big_step(hq, "vague-plan")
    assert len(SEEN["planned"]) == 2 and "Everything else" in SEEN["planned"][1]
    assert [s["title"] for s in plan["steps"]] == ["Write the room map", "Write the parser", "Test the game"]


async def test_a_failed_step_is_replanned(hq, planning_on):
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model="fake:planner-fails")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    plan = await nextactions.load(hq.runtime.broker.r, hq.jobs()[-1].id)
    assert [(s["title"], s["status"]) for s in plan["steps"]] == [
        ("Write the room map", "done"), ("Write the parser", "failed"),
        ("Fix the parser", "done"), ("Test the game", "done")]
    assert plan["revisions"] == 1 and plan["status"] == "partial"
    assert "Step 2 could not finish" in SEEN["revised"][0]


async def test_a_plan_can_stop_early(hq, planning_on):
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model="fake:planner-stops")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    plan = await nextactions.load(hq.runtime.broker.r, hq.jobs()[-1].id)
    assert [s["status"] for s in plan["steps"]] == ["failed", "skipped", "skipped"]
    assert plan["stopped_because"] == "the map is needed for everything else"
    assert "The plan stopped early: the map is needed" in SEEN["final"][0]


async def test_quick_messages_and_agents_with_it_off_dont_plan(hq, planning_on):
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model="fake:planner")
    off = await hq.agent(name="Scarlett", model="fake:planner", next_actions="off")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "thanks!")
    t2 = await hq.thread(off["id"])
    await hq.say(t2["id"], "build me a zork inspired text based game")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Done directly."]
    assert await hq.wait_agent_replies(t2["id"], 1) == ["Done directly."]
    assert "planned" not in SEEN
    assert (await hq.http.get(f"/api/threads/{t2['id']}/plans")).json() == []


async def test_bad_mode_is_refused(hq):
    r = await hq.http.post("/api/agents", json={"name": "X", "model": "fake:echo", "next_actions": "sometimes"})
    assert r.status_code == 422


async def test_a_delegated_task_plans_and_hands_back_a_result(hq, planning_on):
    await hq.start_worker(concurrency=4)
    worker = await hq.agent(name="Hi-Tech", model="fake:planner", description="coder")
    boss = await hq.agent(name="Duke", model="fake:boss", delegates=[worker["id"]])
    t = await hq.thread(boss["id"])
    await hq.say(t["id"], "get the team to build a text adventure game")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Report: Game built"]
    task = next(j for j in hq.jobs() if j.kind.value == "task")
    plan = await nextactions.load(hq.runtime.broker.r, task.id)
    assert plan["kind"] == "task" and plan["depth"] == 1 and plan["status"] == "done"
    assert plan["parent_job_id"] == task.parent_job_id
    # Delegated from a plain turn, not from a next action: the usual gate.
    assert "from_step" not in task.meta
    assert nextactions.DIRECT_AUTO in SEEN["plan_rules"][-1]


async def test_a_planner_that_fails_falls_back_to_one_run(hq, planning_on, monkeypatch):
    await hq.start_worker()

    async def broken(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(hq.workers[0].rt, "_ask_planner", broken)
    a = await hq.agent(name="Hi-Tech", model="fake:planner")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Done directly."]


# --------------------------------------------------------------------------- restarts

HANG = {"step2": 0}


def hanging_planner():
    """Like planner_script, but its first try at step 2 hangs: the worker 'dies' there."""
    base = planner_script()

    async def fn(messages, info):
        first = _first_prompt(messages)
        if first.startswith("[Next actions: step 2") and not any(
                getattr(p, "part_kind", "") == "tool-return" for m in messages for p in getattr(m, "parts", [])):
            HANG["step2"] += 1
            SEEN.setdefault("step2_prompts", []).append(first)
            if HANG["step2"] == 1:
                await asyncio.sleep(3600)
        return base(messages, info)
    fn.plans = True
    return fn


SCRIPTS["planner-hangs"] = hanging_planner()


async def _wait_for(cond, timeout=10.0):
    for _ in range(int(timeout / 0.05)):
        if await cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


async def test_a_restarted_worker_resumes_the_plan_instead_of_starting_over(hq, planning_on):
    HANG["step2"] = 0
    a_worker = await hq.start_worker(name="A")
    agent = await hq.agent(name="Hi-Tech", model="fake:planner-hangs")
    t = await hq.thread(agent["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    r = hq.runtime.broker.r

    async def in_step_2():
        return HANG["step2"] >= 1
    await _wait_for(in_step_2)
    job = hq.jobs()[-1]
    await a_worker.stop(graceful=False)  # a deploy: the worker goes away mid-step
    plan = await nextactions.load(r, job.id)
    assert plan["status"] == "interrupted"
    assert [s["status"] for s in plan["steps"]] == ["done", "pending", "pending"]
    assert await r.ttl(f"ahq:plan:{job.id}") > settings.pad_ttl_hours * 3600  # not the finished expiry
    assert hq.jobs()[-1].plan is None  # not kept until it finishes

    await hq.start_worker(name="B", claim_idle_ms=300)
    assert await hq.wait_agent_replies(t["id"], 1, timeout=20) == ["Your game is ready."]
    assert len(SEEN["planned"]) == 1  # planned once, not again after the restart
    assert [s["n"] for s in SEEN["steps"]].count(1) == 3  # step 1's three requests, once: not redone
    assert "This step was started before and interrupted" in SEEN["step2_prompts"][-1]
    plan = await nextactions.load(r, job.id)
    assert plan["status"] == "done" and plan["resumed"] == 1
    assert [s["status"] for s in plan["steps"]] == ["done", "done", "done"]
    assert any((m.meta or {}).get("kind") == "next_actions_resumed" and "at step 2 of 3" in m.content
               for m in hq.messages(t["id"]))
    assert hq.jobs()[-1].attempts == 2
    assert hq.jobs()[-1].plan["status"] == "done" and hq.jobs()[-1].plan["resumed"] == 1


async def test_stop_ends_the_plan(hq, planning_on):
    HANG["step2"] = 0
    await hq.start_worker()
    agent = await hq.agent(name="Hi-Tech", model="fake:planner-hangs")
    t = await hq.thread(agent["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")

    async def in_step_2():
        return HANG["step2"] >= 1
    await _wait_for(in_step_2)
    job = hq.jobs()[-1]
    assert (await hq.http.post(f"/api/threads/{t['id']}/stop")).status_code == 200
    r = hq.runtime.broker.r

    async def stopped():
        p = await nextactions.load(r, job.id)
        return p and p["status"] == "stopped"
    await _wait_for(stopped)
    plan = await nextactions.load(r, job.id)
    assert [s["status"] for s in plan["steps"]] == ["done", "stopped", "stopped"]
    assert 0 < await r.ttl(f"ahq:plan:{job.id}") <= settings.pad_ttl_hours * 3600

    async def kept():
        p = next(j for j in hq.jobs() if j.id == job.id).plan
        return p and p["status"] == "stopped"
    await _wait_for(kept)


async def test_a_step_retries_when_its_tool_server_is_being_recreated(hq, planning_on, monkeypatch):
    from app import runtime as rt_mod

    monkeypatch.setattr(nextactions, "STEP_RETRY_WAIT", 0)
    w = await hq.start_worker()
    real = w.rt.run_agent
    calls = {"n": 0}

    async def flaky(agent, prompt, deps, **kw):
        if kw.get("step") and prompt.startswith("[Next actions: step 2"):
            calls["n"] += 1
            if calls["n"] == 1:
                raise rt_mod.ToolServerUnreachable("workbench-1", "http://workbench-1:8000", "connection refused")
        return await real(agent, prompt, deps, **kw)
    monkeypatch.setattr(w.rt, "run_agent", flaky)
    agent = await hq.agent(name="Hi-Tech", model="fake:planner")
    t = await hq.thread(agent["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Your game is ready."]
    plan = await nextactions.load(hq.runtime.broker.r, hq.jobs()[-1].id)
    assert [s["status"] for s in plan["steps"]] == ["done", "done", "done"]
    assert plan["steps"][1]["restarts"] == 1 and plan["revisions"] == 0
    assert any((m.meta or {}).get("kind") == "step_retry" and "workbench-1" in m.content
               for m in hq.messages(t["id"]))



def test_the_reply_is_told_which_files_the_steps_already_sent():
    plan = {"steps": [{"n": 1, "title": "Build", "status": "done", "summary": "built", "details": ""}],
            "stopped_because": ""}
    text = nextactions.final_prompt("make a game", plan, worker=False,
                                    files=["tetris_game.tar.gz (att_x, 14 KB)"])
    assert "Files already attached during the steps (they go with your reply): tetris_game.tar.gz" in text
    assert "Send each finished file once" in text
    assert "Don't send files to the user from a step" in nextactions.STEP_RULES


async def test_a_worker_going_away_waits_for_the_plan_to_be_saved(hq, planning_on, monkeypatch):
    # 2026-12-09: the deploy's SQLite test run read the plan as "working": the turn was
    # cancelled, but the job ended before the turn's own cleanup had saved the plan as
    # "interrupted". A slow save makes that race happen every time.
    real_save = nextactions.save

    async def slow_save(*a, **kw):
        await asyncio.sleep(0.3)
        return await real_save(*a, **kw)

    monkeypatch.setattr(nextactions, "save", slow_save)
    HANG["step2"] = 0
    worker = await hq.start_worker(name="A")
    agent = await hq.agent(name="Hi-Tech", model="fake:planner-hangs")
    t = await hq.thread(agent["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")

    async def in_step_2():
        return HANG["step2"] >= 1
    await _wait_for(in_step_2)
    job = hq.jobs()[-1]
    await worker.stop(graceful=False)
    plan = await nextactions.load(hq.runtime.broker.r, job.id)
    assert plan["status"] == "interrupted"


# --------------------------------------------------------------------------- reasoning levels

def leveled_planner(fail_first_try_of: int | None = None):
    """Plans three steps and records the thinking level each request was sent with; a step
    can fail on its first try and finish on the next."""
    tries: dict[int, int] = {}

    def level(info: AgentInfo):
        return info.model_request_parameters.thinking

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        rules, prompt = _instructions(messages), _last_prompt(messages)
        first = _first_prompt(messages)
        if first.startswith("[Next actions: step"):
            prompt = first
        if rules.startswith("You plan next actions for"):
            SEEN.setdefault("levels", []).append(("plan", level(info)))
            return ModelResponse(parts=[TextPart(PLAN)])
        if rules.startswith("You keep the plan of next actions"):
            SEEN.setdefault("levels", []).append(("revise", level(info)))
            return ModelResponse(parts=[TextPart("KEEP")])
        if prompt.startswith("[Next actions: step"):
            n = int(prompt.split("step ", 1)[1].split(" ", 1)[0])
            tries[n] = tries.get(n, 0) + 1
            SEEN.setdefault("levels", []).append((f"step {n}", level(info)))
            SEEN.setdefault("step_texts", []).append(prompt)
            if n == SEEN.get("break_on"):
                raise RuntimeError("the model server is gone")
            if n == fail_first_try_of and tries[n] == 1:
                return _result(info, "failed", "The barrel tests still fail.")
            return _result(info, "done", f"Did step {n}")
        if "[You worked through this request as next actions" in prompt:
            if info.output_tools:
                return _result(info, "done", "Game built", "")
            return ModelResponse(parts=[TextPart("Your game is ready.")])
        return ModelResponse(parts=[TextPart("direct")])

    fn.plans = True
    return fn


def _leveled_model(fail_first_try_of: int | None = None) -> str:
    """A fake model that takes thinking levels (as reasoning models do), running the script."""
    from pydantic_ai.models.function import FunctionModel

    from app.llm import register_model_factory

    script = leveled_planner(fail_first_try_of)
    register_model_factory("levelfake", lambda name: FunctionModel(
        script, model_name=name, profile={"supports_thinking": True}))
    return "levelfake:qwen4"


async def test_plans_reason_harder_than_steps(hq, planning_on):
    # 2026-12-10: planning ran at low (134 reasoning tokens on Basalt's qwen4) while Hi-Tech's
    # steps ran at high (1,089): the reverse of what the setting was for.
    model = _leveled_model()
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model=model, thinking="medium")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    levels = dict(SEEN["levels"])
    assert levels["plan"] == "high"
    assert {levels["step 1"], levels["step 2"], levels["step 3"]} == {"medium"}


async def test_the_planning_level_can_be_set(hq, planning_on):
    model = _leveled_model()
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model=model, thinking="low", plan_thinking="xhigh")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    assert dict(SEEN["levels"])["plan"] == "xhigh"
    bad = await hq.http.put(f"/api/agents/{a['id']}", json={**a, "plan_thinking": "extreme"})
    assert bad.status_code == 422


@pytest.mark.parametrize("setting, level", [(None, "high"), ("xhigh", "xhigh"), ("low", "low")])
async def test_replanning_reasons_at_the_planning_level_too(hq, planning_on, setting, level):
    """After a step that didn't go to plan, and after a message from you: "Reasoning for
    planning" (High unless set), never the level the steps run at."""
    from app.runtime import RunDeps, load_agent

    model = _leveled_model()
    a = await hq.agent(name="Hi-Tech", model=model, thinking="medium", plan_thinking=setting)
    t = await hq.thread(a["id"])
    agent, deps = load_agent(a["id"]), RunDeps(thread_id=t["id"], agent_id=a["id"])
    plan = {"brief": "b", "job_id": "j", "steps": [
        {"n": 1, "title": "Map", "details": "", "status": "failed", "summary": "x"},
        {"n": 2, "title": "Parser", "details": "", "status": "pending"}]}
    await hq.runtime._revise_plan(agent, plan, plan["steps"][0], deps)
    await hq.runtime._revise_plan(agent, plan, None, deps, asked="The user's new message: make it in Go")
    assert SEEN["levels"] == [("revise", level), ("revise", level)]


async def test_a_step_that_fails_gets_one_try_at_the_planning_level(hq, planning_on):
    model = _leveled_model(fail_first_try_of=2)
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model=model, thinking="medium")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    step2 = [lv for who, lv in SEEN["levels"] if who == "step 2"]
    assert step2 == ["medium", "high"]  # the routine try, then one with more room
    assert "An earlier attempt at this step ended failed: The barrel tests still fail." in SEEN["step_texts"][2]
    assert not any(who == "revise" for who, _ in SEEN["levels"])  # it finished: no replan
    plan = await nextactions.load(hq.runtime.broker.r, hq.jobs()[-1].id)
    assert [s["status"] for s in plan["steps"]] == ["done", "done", "done"]
    assert any((m.meta or {}).get("kind") == "step_harder" for m in hq.messages(t["id"]))


async def test_no_harder_try_when_steps_already_run_at_the_planning_level(hq, planning_on):
    model = _leveled_model(fail_first_try_of=2)
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model=model, thinking="high")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    assert [lv for who, lv in SEEN["levels"] if who == "step 2"] == ["high"]  # straight to the replan
    assert any(who == "revise" for who, _ in SEEN["levels"])


def test_harder_retry_level():
    A = SimpleNamespace
    assert nextactions.harder_retry_level(A(thinking="medium", plan_thinking=None)) == "high"
    assert nextactions.harder_retry_level(A(thinking="high", plan_thinking=None)) is None
    assert nextactions.harder_retry_level(A(thinking="low", plan_thinking="medium")) == "medium"
    assert nextactions.harder_retry_level(A(thinking="", plan_thinking=None)) is None  # model default: unknown
    assert nextactions.harder_retry_level(A(thinking="on", plan_thinking=None)) is None


def test_recall_matches_the_request_not_the_plan_and_results_around_it():
    """Memory, the library and skills are matched against what was asked. Matched against the
    step results in a final prompt (notes, files, scratch pad), a vault of journal entries about
    note-taking came up for a stock-market question."""
    request = "Give me a synopsis of the stock market last week and how AI investments moved it."
    plan = {"brief": "A synopsis of last week's stock market and AI's part in it.", "stopped_because": "",
            "steps": [{"n": 1, "title": "Index recap", "details": "Weekly moves of the S&P 500 and Nasdaq.",
                       "status": "done", "summary": "Notes 2-8 on the scratch pad; file market-notes.md",
                       "started_at": None, "finished_at": None},
                      {"n": 2, "title": "AI catalysts", "details": "AI news that moved chip stocks.",
                       "status": "pending", "summary": "", "started_at": None, "finished_at": None}]}
    final = nextactions.final_prompt(request, plan, worker=False, files=["market-notes.md (att_x, 9 KB)"])
    assert nextactions.recall_text(final) == request
    step = nextactions.step_prompt(plan, plan["steps"][1], request)
    assert nextactions.recall_text(step) == (
        "A synopsis of last week's stock market and AI's part in it.\n2. AI catalysts\nAI news that moved chip stocks.")
    assert "scratch pad" not in nextactions.recall_text(step)
    assert nextactions.recall_text("is pve1 down?") == "is pve1 down?"


# --------------------------------------------------------------------------- sources

def test_sources_merge_one_per_url_and_fill_gaps():
    into = [{"url": "https://a.example/x", "title": "", "date_shown": "", "supports": "claim"}]
    nextactions.merge_sources(into, [
        {"url": "https://A.example/x/", "title": "A story", "date_shown": "Dec 13, 2026"},
        {"url": "https://b.example/y", "title": "B"},
        {"url": "", "title": "no url, dropped"},
    ])
    assert [x["url"] for x in into] == ["https://a.example/x", "https://b.example/y"]
    assert into[0] == {"url": "https://a.example/x", "title": "A story",
                       "date_shown": "Dec 13, 2026", "supports": "claim"}


def test_the_reply_gets_every_source_in_full():
    long = "https://news.example/" + "a" * 1500
    plan = {"steps": [
        {"n": 1, "title": "Find", "status": "done", "summary": "found", "details": "x" * 3000,
         "sources": [{"url": long, "title": "Story", "date_shown": "Dec 13, 2026", "supports": "the fact"}]},
        {"n": 2, "title": "Check", "status": "done", "summary": "checked", "details": "",
         "sources": [{"url": long, "title": ""}]}],
        "stopped_because": ""}
    worker = nextactions.final_prompt("research it", plan, worker=True)
    assert f"- {long} \u2014 Story (shows: Dec 13, 2026): the fact" in worker
    assert worker.count(long) == 1  # the same page from two steps is listed once
    assert "put the ones your result rests on in its sources" in worker
    assert "link the ones your reply rests on" in nextactions.final_prompt("research it", plan, worker=False)
    assert "sources:" in nextactions.STEP_RULES


def test_the_reply_lists_a_bounded_number_of_sources():
    many = [{"url": f"https://s.example/{i}"} for i in range(nextactions.MAX_SOURCES + 5)]
    plan = {"steps": [{"n": 1, "title": "Find", "status": "done", "summary": "", "details": "",
                       "sources": many}], "stopped_because": ""}
    text = nextactions.final_prompt("research it", plan, worker=True)
    assert f"https://s.example/{nextactions.MAX_SOURCES - 1}\n" in text
    assert f"https://s.example/{nextactions.MAX_SOURCES}\n" not in text
    assert "and 5 more, kept with the plan" in text


def test_a_result_without_sources_still_reads():
    from app.runtime import WorkResult, sources_text
    old = WorkResult.model_validate({"status": "done", "summary": "x", "details": ""})
    assert old.sources == [] and sources_text(old) == ""
    new = WorkResult.model_validate({"status": "done", "summary": "x", "sources": [
        {"url": "https://a.example", "title": "A", "date_shown": "5 December 2026"}]})
    assert sources_text(new) == "Sources:\n- https://a.example \u2014 A (shows: 5 December 2026)"


async def test_a_delegated_result_keeps_the_sources_its_steps_found(hq, planning_on):
    await hq.start_worker(concurrency=4)
    worker = await hq.agent(name="Scout", model="fake:planner-sources", description="researcher")
    boss = await hq.agent(name="Duke", model="fake:boss", delegates=[worker["id"]])
    t = await hq.thread(boss["id"])
    await hq.say(t["id"], "get the team to research the shipping news")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Report: Game built"]
    task = next(j for j in hq.jobs() if j.kind.value == "task")
    # The final run returned no sources; all three steps' sources came back whole.
    assert [x["url"] for x in task.result["sources"]] == [_step_sources(n)[0]["url"] for n in (1, 2, 3)]
    assert task.result["sources"][1]["date_shown"] == "Dec 2, 2026"
    plan = await nextactions.load(hq.runtime.broker.r, task.id)
    assert plan["steps"][0]["sources"] == _step_sources(1)
    final = SEEN["final"][-1]
    assert _step_sources(3)[0]["url"] in final


# --------------------------------------------------------------------------- the gate

def test_a_list_of_the_same_check_is_one_run():
    auto, nested = (" ".join(r.split()) for r in (nextactions.DIRECT_AUTO, nextactions.DIRECT_NESTED))
    for rule in (auto, nested):
        assert "list" in rule and "one run however many items" in rule
    assert "a later step needs what an earlier one finds" in auto
    assert "already one step of a larger plan" in nested


def test_the_reply_gets_the_notes_and_the_whole_results():
    # Told only that its notes were there, an agent wrote its reply without opening them (2026-12-22).
    long = "a" * 3000 + " the seventeenth item"
    plan = {"steps": [{"n": 1, "title": "Attacks", "status": "done", "summary": long, "details": "d" * 2000 + " end of it"},
                      {"n": 2, "title": "Economy", "status": "done", "summary": "Oil up"}]}
    text = nextactions.final_prompt("r", plan, worker=False, notes="1. Traffic is 80% restored (Example, Dec 22)")
    assert "the seventeenth item" in text and "end of it" in text
    assert "1. Traffic is 80% restored" in text and "check each claim against them" in text and "read_notes" not in text
    small = nextactions.final_prompt("r", plan, worker=False, notes="n" * 9000, room=nextactions.final_room(4096))
    assert len(small) < 9000 and "(the rest: read_notes)" in small
    assert "Your notes from the steps" not in nextactions.final_prompt("r", plan, worker=False)


# The scheduled request that ran as one run of 17 seconds (2026-12-22).
NEWS_TASK = ("Review the latest news headlines and give me an update on how the war is progressing. I want to know "
             "how it's affecting the economy, if there have been any major attacks, and if there is any end in sight.")


def test_independent_findings_get_a_step_each():
    auto = " ".join(nextactions.DIRECT_AUTO.split())
    assert "several different findings" in auto and "even when none needs another" in auto
    assert "Plan steps only when a later step" not in auto  # it contradicted SIZE_RULE's vendor example
    assert "comes from a schedule" in auto and "covering a topic in one task" in auto
    # Small requests still run as one, and so does a task that's already a step of a plan.
    assert "a lookup or two would settle together are one run" in auto
    assert "several different findings" not in " ".join(nextactions.DIRECT_NESTED.split())


async def test_run_now_goes_through_the_same_gate(hq, planning_on):
    await hq.start_worker()
    a = await hq.agent(name="Scout", model="fake:planner", description="covers a whole topic in one task")
    r = await hq.http.post("/api/schedules", json={
        "name": "News", "agent_id": a["id"], "task": NEWS_TASK, "frequency": "daily", "hour": 7, "minute": 0,
        "timezone": "America/New_York"})
    assert r.status_code in (200, 201), r.text
    r = await hq.http.post(f"/api/schedules/{r.json()['id']}/run")
    assert r.status_code == 200, r.text
    thread_id = r.json()["thread_id"]
    await hq.wait_agent_replies(thread_id, 1)
    assert nextactions.DIRECT_AUTO in SEEN["plan_rules"][0]
    [job] = hq.jobs()
    plan = await nextactions.load(hq.runtime.broker.r, job.id)
    assert [s["status"] for s in plan["steps"]] == ["done"] * 3


async def test_work_delegated_from_a_step_gets_the_stricter_gate(hq, planning_on):
    await hq.start_worker(concurrency=4)
    scout = await hq.agent(name="Scout", model="fake:planner", description="opens pages")
    lead = await hq.agent(name="Lead", model="fake:planner-delegator", delegates=[scout["id"]])
    t = await hq.thread(lead["id"])
    await hq.say(t["id"], "check the dates on the three pages for me")
    assert await hq.wait_agent_replies(t["id"], 1) == ["All checked."]
    task = next(j for j in hq.jobs() if j.kind.value == "task")
    assert task.meta.get("from_step") is True
    lead_rules, scout_rules = SEEN["plan_rules"][0], SEEN["plan_rules"][1]
    assert nextactions.DIRECT_AUTO in lead_rules and nextactions.DIRECT_NESTED not in lead_rules
    assert nextactions.DIRECT_NESTED in scout_rules


async def test_always_still_plans_work_delegated_from_a_step(hq, planning_on):
    await hq.start_worker(concurrency=4)
    scout = await hq.agent(name="Planner", model="fake:planner", description="plans everything",
                           next_actions="always")
    lead = await hq.agent(name="Lead2", model="fake:planner-delegator", delegates=[scout["id"]])
    t = await hq.thread(lead["id"])
    await hq.say(t["id"], "check the dates on the three pages for me")
    assert await hq.wait_agent_replies(t["id"], 1) == ["All checked."]
    assert nextactions.DIRECT_ALWAYS in SEEN["plan_rules"][1]


# --------------------------------------------------------------------------- side by side

def test_steps_say_which_earlier_steps_they_need():
    steps = nextactions.parse(PARALLEL_PLAN.replace("| after: 1, 2, 3", "| After: 1, 3, 9."))["steps"]
    assert [s.get("after") for s in steps] == [[], [], [], [1, 3]]
    assert steps[0]["details"] == "ping alpha and note the time"
    plain = nextactions.parse(PLAN)["steps"]
    assert all("after" not in s for s in plain)  # no ending: each waits for the one before


def test_every_planner_prompt_shows_the_after_ending_in_its_format():
    # Offered only as an extra, with no ending in the format to copy, it was left off steps
    # that could have run together (2026-12-22).
    values = {"name": "x", "max_steps": 8, "direct_rule": "", "requests": 40, "why": "without result"}
    for rules in (nextactions.PLAN_RULES, nextactions.REVISE_RULES, nextactions.MESSAGE_RULES,
                  nextactions.SPLIT_RULES):
        on = nextactions.rules_for(rules, parallel=True, **values)
        off = nextactions.rules_for(rules, parallel=False, **values)
        assert nextactions.PARALLEL_RULE.strip() in on and "after:" not in off
        shown = [ln for ln in on.splitlines() if ln.startswith(("1. <", "2. <"))]
        assert shown and all("| after: " in ln for ln in shown)
        assert "{" not in on and "{" not in off
    assert "the numbers of the steps it needs" in nextactions.rules_for(nextactions.PLAN_RULES, parallel=True, **values)
    assert "finished steps needn't be named" in nextactions.rules_for(
        nextactions.REVISE_RULES, parallel=True, replan=True, **values)


def test_ready_steps_follow_what_each_step_needs():
    plan = {"steps": [{"n": 1, "title": "One", "status": "pending"},
                      {"n": 2, "title": "Two", "status": "pending", "after": []},
                      {"n": 3, "title": "Three", "status": "pending"},
                      {"n": 4, "title": "Four", "status": "pending", "after": [2]}]}
    assert [s["n"] for s in nextactions.ready_steps(plan, 4)] == [1, 2]
    assert [s["n"] for s in nextactions.ready_steps(plan, 1)] == [1]
    plan["steps"][0]["status"] = plan["steps"][1]["status"] = "done"
    assert [s["n"] for s in nextactions.ready_steps(plan, 4)] == [3, 4]
    plan["steps"][1]["details"] = "beta was slow"
    text = nextactions.step_prompt({"brief": "b", **plan}, plan["steps"][3], "r")
    assert "What step 2 left for the next steps:\nbeta was slow" in text


async def test_independent_steps_run_side_by_side(hq, planning_on):
    await hq.start_worker()
    a = await hq.agent(name="Pinger", model="fake:planner-parallel")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "check the three hosts and compare them")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Compared."]
    assert SEEN["max_running"] == 3 and SEEN["order"][-1] == 4
    assert nextactions.PARALLEL_RULE.strip() in SEEN["plan_rules"][0]
    assert "What step 1 left" in SEEN["step_texts"][4] and "What step 3 left" in SEEN["step_texts"][4]
    task = next(j for j in hq.jobs() if j.kind.value == "turn")
    assert [s["status"] for s in task.plan["steps"]] == ["done"] * 4


async def test_one_slot_runs_them_in_turn(hq, planning_on, monkeypatch):
    monkeypatch.setenv("AHQ_PLAN_MAX_PARALLEL", "1")
    reload_settings()
    try:
        await hq.start_worker()
        a = await hq.agent(name="Pinger1", model="fake:planner-parallel")
        t = await hq.thread(a["id"])
        await hq.say(t["id"], "check the three hosts and compare them")
        assert await hq.wait_agent_replies(t["id"], 1) == ["Compared."]
        assert SEEN["max_running"] == 1 and SEEN["order"] == [1, 2, 3, 4]
        assert "after: none" not in SEEN["plan_rules"][0]  # the planner isn't told about it
    finally:
        monkeypatch.delenv("AHQ_PLAN_MAX_PARALLEL")
        reload_settings()


def test_width_is_the_models_slots(hq, monkeypatch):
    from app import runtime as rt_mod
    from app.models import ModelProvider, ProviderKind
    monkeypatch.delenv("AHQ_PLAN_MAX_PARALLEL", raising=False)
    reload_settings()
    with db.session() as s:
        p = ModelProvider(name="basalt-test", kind=ProviderKind.openai_compatible,
                          base_url="http://basalt:8000/v1", max_concurrent=0,
                          model_max_concurrent={"inkling": 4, "qwen4": 1, "gemma": 2})
        s.add(p)
        s.commit()
        pid = p.id
    monkeypatch.setattr(rt_mod, "desktop_servers", lambda agent: [])
    deps = rt_mod.RunDeps(thread_id="t", agent_id="a")
    w = lambda model: hq.runtime._step_width(SimpleNamespace(name="x", provider_id=pid, model=model), deps)
    assert (w("inkling"), w("gemma"), w("qwen4"), w("other")) == (4, 2, 1, 4)
    monkeypatch.setattr(rt_mod, "desktop_servers", lambda agent: ["desktop-1"])
    assert w("inkling") == 1  # steps share one browser


# --------------------------------------------------------------------------- files and the gate

def test_following_one_item_through_is_one_run():
    for rule in (nextactions.DIRECT_AUTO, nextactions.DIRECT_NESTED):
        assert "Following one item through" in " ".join(rule.split())
    assert "Ask for a file only from whoever can make one" in " ".join(nextactions.PLAN_RULES.split())


def test_planners_and_delegators_know_who_can_make_files(hq, monkeypatch):
    from app import runtime as rt_mod
    bench = SimpleNamespace(resource_id="res1", desktop=False, name="workbench-1", description="")
    desk = SimpleNamespace(resource_id="res2", desktop=True)
    mqtt = SimpleNamespace(resource_id=None, desktop=False, name="mqtt", description="",
                           url="http://mqtt:8780/mcp", command=None, args=[])
    lab = SimpleNamespace(resource_id="res3", desktop=False, name="lab", description="")  # no files there
    monkeypatch.setattr(rt_mod.resources, "kinds", lambda s: {"res1": "workbench", "res2": "desktop", "res3": "lab"})
    servers = {"coder": [bench, mqtt], "browser": [desk], "lead": [mqtt, lab]}
    monkeypatch.setattr(rt_mod, "agent_tool_servers", lambda a: servers[a.id])
    coder = SimpleNamespace(id="coder", name="Hi-Tech", description="writes code", pronouns="")
    browser = SimpleNamespace(id="browser", name="Snake Eyes", description="browses", pronouns="")
    lead = SimpleNamespace(id="lead", name="Duke", description="supervisor", pronouns="")
    assert rt_mod.keeps_files(coder) and not rt_mod.keeps_files(browser) and not rt_mod.keeps_files(lead)
    monkeypatch.setattr(rt_mod, "allowed_delegates", lambda a: [coder, browser])
    roster = rt_mod.team_roster(lead)
    assert "- Hi-Tech: writes code [has a workbench: can make files]" in roster
    assert "- Snake Eyes: browses [no workbench: can't make files, ask for findings in its result]" in roster
    about = hq.runtime._about_for_planner(lead)
    assert "Duke has no workbench: it can't make files" in about
    assert "Hi-Tech (writes code; has a workbench: can make files)" in about


def test_after_is_read_whatever_the_rest_of_the_line_looks_like():
    # Seen 2026-12-15: a planner wrote a dash where the first pipe goes, and steps it marked
    # independent ran in turn because their after: ending was taken for the details.
    plan = nextactions.parse("""BRIEF: Research the economic impact.
1. Oil settlement search — find Brent and WTI settlements. Output: readings and URLs. | after: none
2. US retail gasoline — find the EIA and AAA readings. | after: none
3. Compare | compare the readings
   | after: 1, 2
4. Write it up | the brief | after: 3""")
    steps = plan["steps"]
    assert [s.get("after") for s in steps] == [[], [], [1, 2], [3]]
    assert steps[0]["title"] == "Oil settlement search"
    assert steps[0]["details"] == "find Brent and WTI settlements. Output: readings and URLs."
    assert steps[2]["details"] == "compare the readings" and "n" not in steps[0]



# --------------------------------------------------------------------------- earlier notes, desktops

def test_recall_skips_the_pointer_to_earlier_notes():
    task = "Find the Dragos source." + nextactions.EARLIER_PADS_MARK + " are still on their scratch pads.]"
    assert nextactions.recall_text(task) == "Find the Dragos source."


async def test_a_follow_up_task_is_told_where_its_earlier_notes_are(hq, planning_on):
    await hq.start_worker(concurrency=4)
    scout = await hq.agent(name="Noter", model="fake:note-taker", description="keeps notes")
    boss = await hq.agent(name="Chief", model="fake:boss", delegates=[scout["id"]])
    t = await hq.thread(boss["id"])
    await hq.say(t["id"], "find the Dragos report")
    await hq.wait_agent_replies(t["id"], 1)
    first = next(j for j in hq.jobs() if j.kind.value == "task")
    assert nextactions.EARLIER_PADS_MARK not in SEEN["tasks"][0]
    await hq.say(t["id"], "now give me the source already in your notes")
    await hq.wait_agent_replies(t["id"], 2)
    follow_up = SEEN["tasks"][1]
    assert nextactions.EARLIER_PADS_MARK in follow_up
    assert f'read_notes(job_id="{first.id}"): 1 notes from' in follow_up
    other = await hq.thread(boss["id"])  # another conversation: not its notes to point at
    await hq.say(other["id"], "find the Dragos report")
    await hq.wait_agent_replies(other["id"], 1)
    assert nextactions.EARLIER_PADS_MARK not in SEEN["tasks"][2]


async def test_an_agent_set_to_one_run_works_a_task_from_a_plan_in_one_run(hq, planning_on):
    await hq.start_worker(concurrency=4)
    browser = await hq.agent(name="Browser", model="fake:planner", description="browses",
                             from_plan="one_run")
    lead = await hq.agent(name="Lead3", model="fake:planner-delegator", delegates=[browser["id"]])
    t = await hq.thread(lead["id"])
    await hq.say(t["id"], "check the dates on the three pages for me")
    assert await hq.wait_agent_replies(t["id"], 1) == ["All checked."]
    task = next(j for j in hq.jobs() if j.kind.value == "task")
    assert task.meta.get("from_step") is True
    assert len(SEEN["plan_rules"]) == 1  # only the lead planned; the browser's task ran as one run
    assert task.plan is None
    got = (await hq.http.get(f"/api/agents/{browser['id']}")).json()
    assert got["from_plan"] == "one_run"


async def test_from_plan_is_checked(hq):
    r = await hq.http.post("/api/agents", json={"name": "Odd", "model": "fake:echo", "from_plan": "sometimes"})
    assert r.status_code == 422 and "from_plan" in r.text
    a = await hq.agent(name="Default", model="fake:echo")
    assert a["from_plan"] == "decide"
