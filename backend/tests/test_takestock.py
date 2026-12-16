"""A run going round in circles: it remembers what it concluded, then takes stock and starts
fresh on the same model, before the fallback.

Regression (2026-12-16): a local model made 250 requests without testing the cause it had
found seven times over; its earlier thoughts were gone from its context each time."""

from __future__ import annotations

import pytest
from pydantic_ai.messages import (ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart,
                                  ToolReturnPart, UserPromptPart)
from pydantic_ai.models.function import AgentInfo

from app import context, takestock

from .conftest import SCRIPTS, _last_prompt


def run(steps: int, thought: int = 4000, signature: str | None = None) -> list:
    msgs: list = [ModelRequest(parts=[UserPromptPart("find the bug")])]
    for i in range(steps):
        msgs += [ModelResponse(parts=[ThinkingPart(f"start{i} " + "y " * (thought // 2) + f"so it's not line {i}.",
                                                   signature=signature),
                                      ToolCallPart("run", {"n": i}, tool_call_id=f"r{i}")]),
                 ModelRequest(parts=[ToolReturnPart("run", "ok", tool_call_id=f"r{i}")])]
    return msgs


def thoughts(msgs: list) -> list[str]:
    return [p.content for m in msgs for p in m.parts if isinstance(p, ThinkingPart)]


# -- remembering --------------------------------------------------------------------------


def test_earlier_thoughts_keep_their_start_and_their_conclusion():
    msgs = run(6)
    out = thoughts(context.shorten_old_thinking(msgs, 65_536))
    assert len(out) == 6
    assert all(t.startswith(f"start{i} ") and t.endswith(f"not line {i}.") for i, t in enumerate(out))
    assert all(len(t) < 520 for t in out[:-1]) and len(out[-1]) > 4000  # the latest is whole
    assert len(thoughts(msgs)[0]) > 4000  # the stored history is untouched


def test_thoughts_stay_within_their_share_and_the_prompt_changes_rarely():
    window = 65_536
    firsts = []
    for n in range(60, 84):
        out = thoughts(context.shorten_old_thinking(run(n), window))
        assert sum(map(len, out[:-1])) / 3.5 <= window * context.THOUGHTS_SHARE * 1.05
        firsts.append(out[0].split()[0])
    assert len(set(firsts)) <= 3  # the oldest go twelve at a time, so the server's cache holds


def test_signed_thoughts_and_small_windows_are_left_out_as_before():
    assert len(thoughts(context.shorten_old_thinking(run(6, signature="sig"), 65_536))) == 1
    assert len(thoughts(context.shorten_old_thinking(run(6), None))) == 1


def test_shortening_twice_changes_nothing_more():
    once = context.shorten_old_thinking(run(8), 65_536)
    assert context.shorten_old_thinking(once, 65_536) == once


# -- when ---------------------------------------------------------------------------------

READ = {"annotations": {"readOnlyHint": True}}
CUT_OK = {"meta": {"agent_hq/interrupt": "ok"}}


@pytest.mark.parametrize("name,meta,args,looks", [
    ("wb_read_file", READ, {"path": "a.py"}, True),
    ("wb_run_shell", CUT_OK, {"command": "go test ./... 2>&1 | tail -20"}, True),
    ("wb_run_shell", CUT_OK, {"command": "python t.py > /tmp/out.txt 2>/dev/null"}, True),
    ("wb_run_python", CUT_OK, {"code": "print(1 if 3 > 2 else 0)\nprint(open('a').read())"}, True),
    ("wb_run_shell", CUT_OK, {"command": "rm -rf /tmp/x && mkdir -p /tmp/x && ls"}, True),
    ("wb_run_shell", CUT_OK, {"command": "cd src && rm -rf old"}, False),
    ("wb_run_shell", CUT_OK, {"command": "sed -i 's/a/b/' main.go"}, False),
    ("wb_run_shell", CUT_OK, {"command": "cat > main.go <<'EOF'\npackage main\nEOF"}, False),
    ("wb_run_python", CUT_OK, {"code": "open('out.csv', 'w').write(x)"}, False),
    ("recall", None, {}, True), ("look", None, {}, True),
    ("note", None, {}, False), ("delegate", None, {}, False), ("wb_write_file", {}, {}, False),
])
def test_what_counts_as_only_looking(name, meta, args, looks):
    p = takestock.Progress(limit=5)
    p.request(3)
    p.did(name, meta, args)
    assert (p.last == 0) is looks


def test_it_stops_after_the_limit_and_progress_starts_the_count_again():
    p = takestock.Progress(limit=5)
    for n in range(5):
        p.request(n)
    p.did("note", None)  # in request 4
    for n in range(5, 9):
        p.request(n)
    with pytest.raises(takestock.Stuck) as e:
        p.request(9)
    assert e.value.requests == 5
    off = takestock.Progress(limit=0)
    off.request(10_000)  # 0 = never


# -- the log and the list -----------------------------------------------------------------


def test_the_log_fits_and_keeps_thoughts_over_tool_results():
    msgs = run(40)
    text = takestock.digest(msgs, 20_000)
    assert len(text) <= 20_100
    assert "THOUGHT: start0 " in text and "not line 39." in text
    assert len(takestock.digest(run(300), 20_000)) <= 20_100


SAID = """Here's my list:
FACT: the loop runs at 60 Hz (main.go:120)
IDEA: assets fail to load | TESTED | logged the paths, all found
- **IDEA:** lastFrame is never set, so dt is 0 | REASONED | it looked set on line 40
IDEA: lastFrame is never set, so dt is 0 | OPEN | print dt
IDEA: the timer is too coarse | untested | would need a longer run
NEXT: print dt"""


def test_untested_ideas_come_first():
    got = takestock.parse(SAID)
    assert [i for i, _ in got["untested"]] == ["lastFrame is never set, so dt is 0", "the timer is too coarse"]
    assert [i for i, _ in got["tested"]] == ["assets fail to load"]
    text = takestock.note(41, "and the last 40 changed nothing", "- 40 tool calls", SAID)
    assert text.index("NOT TESTED") < text.index("lastFrame is never set") < text.index("Tested and settled")
    assert "41 model requests" in text and "Start with the untested ones" in text


def test_a_list_in_another_shape_is_passed_on_as_written():
    assert "I think it's the clock" in takestock.note(9, "x", "- did", "I think it's the clock.")
    assert "- did" in takestock.note(9, "x", "- did", "")  # nothing to be had: what it did


def test_the_agent_is_told_the_log_is_shortened():
    # 2026-12-16: qwen4 took a result cut short in the log for one it had never read.
    cut = takestock.digest([ModelRequest(parts=[ToolReturnPart("read", "x" * 5000, tool_call_id="r")])], 9000)
    assert " … " in cut and '" … "' in takestock.RULES.format(name="A", n=1, why="x")


# -- end to end (needs Valkey) --------------------------------------------------------------

SEEN: dict = {}


def circler(messages, info: AgentInfo) -> ModelResponse:
    """Looks and looks, until it's started fresh with its list."""
    text = "\n".join(str(getattr(p, "content", "")) for m in messages for p in m.parts)
    if "looking back over your own work" in (info.instructions or ""):
        SEEN["log"] = text
        return ModelResponse(parts=[TextPart(SAID)])
    if "NOT TESTED" in text and not SEEN.get("hopeless"):
        SEEN["fresh"] = _last_prompt(messages)
        SEEN["kinds"] = [p.part_kind for m in messages for p in m.parts]
        return ModelResponse(parts=[TextPart("dt was 0. Fixed.")])
    SEEN["requests"] = SEEN.get("requests", 0) + 1
    SEEN["sent"] = text
    SEEN["most"] = max(SEEN.get("most", 0), sum(isinstance(p, ThinkingPart) for m in messages for p in m.parts))
    return ModelResponse(parts=[ThinkingPart(f"reading again, number {SEEN['requests']}" + " x" * 150
                                             + f" middle{SEEN['requests']}." + " y" * 600),
                                ToolCallPart("job_status", {"job_id": f"j{SEEN['requests']}"})])


def rescuer(messages, info: AgentInfo) -> ModelResponse:
    SEEN["fallback"] = True
    return ModelResponse(parts=[TextPart("the fallback did it")])


SCRIPTS.update({"circler": circler, "rescuer": rescuer})


async def circling(hq, **agent):
    SEEN.clear()
    SEEN.update(agent.pop("seen", {}))
    await hq.start_worker()
    w = await hq.agent(name="Helper", description="x", model="fake:worker")
    a = await hq.agent(name="Local", model="fake:circler", delegates=[w["id"]], **agent)
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "find the bug")
    reply = (await hq.wait_agent_replies(t["id"], 1))[0]
    msgs = (await hq.http.get(f"/api/threads/{t['id']}/messages")).json()
    return reply, [(m.get("meta") or {}).get("kind") for m in msgs if m["role"] == "event"]


async def test_a_stuck_run_starts_fresh_on_its_own_model(hq):
    reply, kinds = await circling(hq, fresh_start=8, fallback_model="fake:rescuer")
    assert reply == "dt was 0. Fixed." and "fallback" not in SEEN
    assert SEEN["requests"] == 8 and kinds.count("fresh_start") == 1
    assert SEEN["fresh"].startswith("find the bug") and "tool-call" not in SEEN["kinds"]
    assert "number 1" in SEEN["log"] and "number 8" in SEEN["log"]  # its whole run
    assert SEEN["most"] == 7 and "middle1." not in SEEN["sent"]  # earlier thoughts sent as gists
    assert "middle1." in SEEN["log"]  # while the run's own record keeps them whole


async def test_out_of_requests_starts_fresh_before_the_fallback(hq):
    reply, kinds = await circling(hq, fresh_start=100, max_requests=6, fallback_model="fake:rescuer")
    assert reply == "dt was 0. Fixed." and "fallback" not in SEEN and "fresh_start" in kinds


async def test_once_for_each_reason_then_the_fallback(hq):
    reply, kinds = await circling(hq, fresh_start=6, fallback_model="fake:rescuer", seen={"hopeless": True})
    assert reply == "the fallback did it" and SEEN["requests"] == 6 + 50 + 50
    assert kinds.count("fresh_start") == 2 and kinds.count("model_fallback") == 1


async def test_zero_turns_it_off(hq):
    reply, kinds = await circling(hq, fresh_start=0, max_requests=6, fallback_model="fake:rescuer")
    assert reply == "the fallback did it" and "fresh_start" not in kinds
