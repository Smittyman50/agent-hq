"""Agents keep what they were told apart from what they think (seen 2026-12-27: asked for the
weather in 24064, a supervisor handed it on as "24064 (Dickerson, Maryland)". It's in Virginia).
Whether a model keeps to it can't be tested here; that every agent is told can."""

from __future__ import annotations

from app import nextactions
from app.models import AgentDef, Role

from .conftest import SCRIPTS, _instructions, _naming_the_chat, boss, worker_fn

TOLD: dict[str, str] = {}
TASK: dict[str, str] = {}


def _noting(name, fn):
    def run(messages, info):
        if not _naming_the_chat(messages):
            TOLD[name] = " ".join(_instructions(messages).split())
            for t in info.function_tools:
                if t.name in ("delegate", "spawn_subagent"):
                    TASK[t.name] = " ".join(t.parameters_json_schema["properties"]["task"]["description"].split())
        return fn(messages, info)
    return run


SCRIPTS.update({"noting-boss": _noting("boss", boss(False)), "noting-worker": _noting("worker", worker_fn)})


async def test_every_agent_is_told(hq):
    TOLD.clear(), TASK.clear()
    w = await hq.agent(name="Scarlett", model="fake:noting-worker", next_actions="off")
    a = await hq.agent(name="Duke", model="fake:noting-boss", delegates=[w["id"]], next_actions="off", subagent_mode="allowed")
    t = await hq.thread(a["id"])
    await hq.start_worker()
    await hq.say(t["id"], "What's the weather in 24064?")
    await hq.wait_agent_replies(t["id"], 1)
    assert any(m.role == Role.agent for m in hq.messages(t["id"]))
    for name in ("boss", "worker"):  # the one you talk with, and the one it hands work to
        assert "Keep what you were told apart from what you think." in TOLD[name]
    assert "no detail you only believe" in TOLD["boss"] and "no detail you only believe" not in TOLD["worker"]
    assert set(TASK) == {"delegate", "spawn_subagent"} and all("none that you guessed" in x for x in TASK.values())


def test_so_is_the_planner():
    assert "don't add what you think one stands for" in " ".join(nextactions.PLAN_RULES.split())
    assert AgentDef(name="x").next_actions == "auto"  # agents plan unless you turn it off
