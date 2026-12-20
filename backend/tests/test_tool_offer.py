"""Tools on demand: each model call is offered the tools the agent is likely to use, and the
rest are listed in load_tools (app/tool_offer.py)."""

from __future__ import annotations

import dataclasses

import pytest
from pydantic_ai import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.messages import ModelRequest

from app import db, tool_offer
from app.config import reload_settings
from app.models import Job, JobKind, JobStatus

from .conftest import SCRIPTS

PROBE: dict = {}


def _hidden(desc: str) -> list[str]:
    return desc.split("aren't loaded yet: ", 1)[1].rstrip(".").split(", ")


def probe(messages, info):
    """Records the tools offered on each request. With PROBE['mode'] 'load' it loads a
    hidden tool through load_tools; with 'direct' it calls one without loading it."""
    names = {t.name: t.description or "" for t in info.function_tools}
    PROBE.setdefault("requests", []).append(names)
    first = len(PROBE["requests"]) == 1
    if first and "load_tools" in names and PROBE.get("mode"):
        hidden = _hidden(names["load_tools"])
        target = next(h for h in hidden if h not in tool_offer.HOUSEKEEPING)
        PROBE["target"] = target
        if PROBE["mode"] == "load":
            return ModelResponse(parts=[ToolCallPart("load_tools", {"names": [target, "no_such_tool"]})])
        return ModelResponse(parts=[ToolCallPart(target, {})])
    if info.output_tools:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                                                 {"status": "done", "summary": "probed"})])
    return ModelResponse(parts=[TextPart("probed")])


SCRIPTS["offer-probe"] = probe


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    PROBE.clear()
    tool_offer.forget_cache()
    monkeypatch.setenv("AHQ_TOOLS_ON_DEMAND", "1")
    reload_settings()
    yield
    tool_offer.forget_cache()


def _history(agent_id: str, thread_id: str, tools: list[str], jobs: int = tool_offer.MIN_HISTORY) -> None:
    with db.session() as s:
        for _ in range(jobs):
            s.add(Job(kind=JobKind.task, origin_thread_id=thread_id, assignee_agent_id=agent_id,
                      task="earlier work", status=JobStatus.done,
                      meta={"trace": [{"tool": t} for t in tools]}))
        s.commit()


# --------------------------------------------------------------------------- the rules

def test_what_is_offered_up_front():
    new = tool_offer.Offer(recent=None)
    assert new.up_front("browser_drag") and new.up_front("propose_goal")
    working_new = tool_offer.Offer(recent=None, working=True)
    assert working_new.up_front("browser_drag") and not working_new.up_front("propose_goal")
    seasoned = tool_offer.Offer(recent=frozenset({"browser_click", "remember"}),
                                named=frozenset({"look", "propose_goal"}), working=True)
    assert seasoned.up_front("browser_click") and seasoned.up_front("look")
    assert not seasoned.up_front("browser_drag")
    assert seasoned.up_front("remember")          # housekeeping it has used
    assert not seasoned.up_front("propose_goal")  # named in the rules, but housekeeping in a task
    chat = dataclasses.replace(seasoned, working=False)
    assert chat.up_front("propose_goal") and chat.up_front("suggest_knowledge")


def test_tools_named_in_the_instructions():
    text = ("Call `ask_user_to_take_over` with a reason. Use `look` or `locate(...)`. "
            "Read `the docs` and **bold**.")
    assert {"ask_user_to_take_over", "look", "locate"} <= tool_offer.named_in(text)


# --------------------------------------------------------------------------- in a run

async def test_a_new_agent_gets_every_tool(hq):
    await hq.start_worker()
    a = await hq.agent(name="Rookie", model="fake:offer-probe")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "look around")
    assert await hq.wait_agent_replies(t["id"], 1) == ["probed"]
    assert "load_tools" not in PROBE["requests"][0]


async def test_unused_tools_wait_in_load_tools_until_loaded(hq):
    await hq.start_worker()
    a = await hq.agent(name="Veteran", model="fake:offer-probe")
    t = await hq.thread(a["id"])
    _history(a["id"], t["id"], ["note"])
    PROBE["mode"] = "load"
    await hq.say(t["id"], "look around")
    assert await hq.wait_agent_replies(t["id"], 1) == ["probed"]
    first, second = PROBE["requests"][0], PROBE["requests"][1]
    hidden = _hidden(first["load_tools"])
    assert "note" in first and hidden and not set(hidden) & set(first)
    assert "propose_goal" in first  # housekeeping is offered in a chat turn
    assert PROBE["target"] in second  # loaded: offered from the next request on
    assert PROBE["target"] not in _hidden(second.get("load_tools", "aren't loaded yet: x."))
    turn = next(j for j in hq.jobs() if j.kind == JobKind.turn)
    assert turn.meta["trace"][0]["tool"] == "load_tools"


async def test_calling_a_tool_that_isnt_loaded_loads_it(hq):
    await hq.start_worker()
    a = await hq.agent(name="Hasty", model="fake:offer-probe")
    t = await hq.thread(a["id"])
    _history(a["id"], t["id"], ["note"])
    PROBE["mode"] = "direct"
    await hq.say(t["id"], "look around")
    assert await hq.wait_agent_replies(t["id"], 1) == ["probed"]
    assert PROBE["target"] not in PROBE["requests"][0]
    assert PROBE["target"] in PROBE["requests"][1]


async def test_it_can_be_turned_off(hq, monkeypatch):
    monkeypatch.setenv("AHQ_TOOLS_ON_DEMAND", "0")
    reload_settings()
    await hq.start_worker()
    a = await hq.agent(name="Everything", model="fake:offer-probe")
    t = await hq.thread(a["id"])
    _history(a["id"], t["id"], ["note"])
    await hq.say(t["id"], "look around")
    assert await hq.wait_agent_replies(t["id"], 1) == ["probed"]
    assert "load_tools" not in PROBE["requests"][0] and "propose_goal" in PROBE["requests"][0]


async def test_housekeeping_waits_in_delegated_work(hq):
    await hq.start_worker(concurrency=4)
    worker = await hq.agent(name="Scout", model="fake:offer-probe", description="looks things up")
    boss = await hq.agent(name="Duke", model="fake:boss", delegates=[worker["id"]])
    t = await hq.thread(boss["id"])
    await hq.say(t["id"], "find out what's new")
    assert await hq.wait_agent_replies(t["id"], 1) == ["Report: probed"]
    offered = PROBE["requests"][0]
    assert "propose_goal" not in offered and "suggest_knowledge" not in offered
    assert "propose_goal" in _hidden(offered["load_tools"])
    assert "note" in offered  # the rest is as before for an agent with no history


async def test_recent_tools_need_enough_history(hq):
    a = await hq.agent(name="Counted", model="fake:offer-probe")
    t = await hq.thread(a["id"])
    _history(a["id"], t["id"], ["browser_click"], jobs=tool_offer.MIN_HISTORY - 1)
    _history(a["id"], t["id"], [], jobs=3)  # jobs without tool calls don't count
    assert tool_offer.recent_tools(a["id"]) is None
    tool_offer.forget_cache(a["id"])
    _history(a["id"], t["id"], ["look"], jobs=1)
    assert tool_offer.recent_tools(a["id"]) == {"browser_click", "look"}


# --- names without their server's prefix (seen 2026-12-20: try_in_terminal) -----------------

def test_resolve_finds_a_tool_by_its_name_without_the_prefix():
    have = {"workbench-1_try_in_terminal", "workbench-1_run_shell", "look_at_file", "lab_mon_get_cpu",
            "lab_mon_get_disk"}
    assert tool_offer.resolve("workbench-1_try_in_terminal", have) == "workbench-1_try_in_terminal"
    assert tool_offer.resolve("try_in_terminal", have) == "workbench-1_try_in_terminal"
    assert tool_offer.resolve("Try-In-Terminal", have) == "workbench-1_try_in_terminal"
    assert tool_offer.resolve("look at file", have) == "look_at_file"
    assert tool_offer.resolve("terminal", have) is None      # the end of a tool's own name isn't it
    assert tool_offer.resolve("in_terminal", have) is None
    assert tool_offer.resolve("file", have) is None
    assert tool_offer.resolve("get_cpu", have) == "lab_mon_get_cpu"  # a prefix with an underscore of its own
    assert tool_offer.resolve("no_such_tool", have) is None


def test_resolve_refuses_to_guess_between_two_servers():
    have = {"workbench-1_run_shell", "desktop-1_run_shell"}
    assert tool_offer.resolve("run_shell", have) is None
    assert tool_offer.resolve("desktop-1_run_shell", have) == "desktop-1_run_shell"


@dataclasses.dataclass
class _Deps:
    hidden_tools: set
    loaded_tools: set
    shown_tools: set


class _Ctx:
    def __init__(self, deps):
        self.deps = deps


async def _load(deps, names):
    fn = tool_offer.toolset().tools["load_tools"].function
    return await fn(_Ctx(deps), names)


async def test_load_tools_takes_a_short_name_and_says_the_full_one():
    deps = _Deps({"workbench-1_try_in_terminal"}, set(), {"workbench-1_run_shell"})
    out = await _load(deps, ["try_in_terminal", "run_shell", "nope"])
    assert out["loaded"] == ["workbench-1_try_in_terminal"]
    assert deps.loaded_tools == {"workbench-1_try_in_terminal"}
    assert out["already_offered"] == ["workbench-1_run_shell"]
    assert out["names"] == {"try_in_terminal": "workbench-1_try_in_terminal",
                            "run_shell": "workbench-1_run_shell"}
    assert out["unknown"] == ["nope"]
