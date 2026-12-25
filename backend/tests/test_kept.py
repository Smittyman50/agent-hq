"""Kept results: what the trim shortens can be read back (app/kept.py)."""

from __future__ import annotations

import json
import re

from pydantic_ai import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo

from app import context, kept

from .conftest import SCRIPTS, _tool_returns


def _run(results: list[tuple[str, dict, object]]):
    msgs = [ModelRequest(parts=[UserPromptPart(content="go")])]
    for i, (tool, args, result) in enumerate(results):
        msgs += [ModelResponse(parts=[ToolCallPart(tool, args, tool_call_id=f"c{i}")]),
                 ModelRequest(parts=[ToolReturnPart(tool, result, tool_call_id=f"c{i}")])]
    return msgs


def _returns(msgs) -> list[str]:
    return [p.content for m in msgs for p in m.parts if isinstance(p, ToolReturnPart)]


def test_a_shortened_result_names_the_whole_one_even_when_shortened_again():
    shelf = kept.Shelf()
    pages = [f"page {i} " + "word " * 1500 for i in range(12)]
    msgs = _run([("fetch_page", {"url": f"u{i}"}, p) for i, p in enumerate(pages)])
    once = context.make_trimmer(18_000, window=32_768, shelf=shelf)(msgs)
    rid, n = kept.named_in(_returns(once)[0])
    assert n == len(pages[0]) and shelf.items[rid]["text"] == pages[0]
    assert shelf.items[rid]["tool"] == "fetch_page" and shelf.items[rid]["args"] == {"url": "u0"}
    # Tighter: the same name and length, and the short text isn't kept in place of the whole.
    shelf.items.clear()
    twice = context.make_trimmer(4_000, window=32_768, shelf=shelf)(once)
    first = next(c for c in _returns(twice) if c.startswith("page 0 ")) if any(
        c.startswith("page 0 ") for c in _returns(twice)) else None
    assert first is None or kept.named_in(first) == (rid, n)
    assert all(len(it["text"]) > 7000 for it in shelf.items.values())
    assert context.history_tokens(twice) <= 4_000


def test_shortening_twice_keeps_the_name():
    shelf = kept.Shelf()
    msgs = _run([("lab_logs", {}, "line " * 2000)])
    keep = context.keeper(msgs, shelf)
    part = msgs[2].parts[0]
    a = context.shortened(part, part.content, 1200, keep)
    b = context.shortened(part, a, 120, keep)
    assert kept.named_in(a) == kept.named_in(b) and kept.named_in(b)[1] == 10_000
    assert len(shelf.items) == 1 and len(b) < 240


def test_a_result_too_big_for_the_window_is_kept_too():
    shelf = kept.Shelf()
    msgs = _run([("browser_snapshot", {}, "x" * 400_000)])
    out = context.make_trimmer(8000, shelf=shelf)(msgs)
    text = _returns(out)[0]
    rid, n = kept.named_in(text)
    assert n == 400_000 and len(shelf.items[rid]["text"]) == 400_000 and "Ask for less" in text


def test_file_reads_and_read_back_pages_are_not_kept():
    shelf = kept.Shelf()
    msgs = _run([("workbench-1_read_file", {"path": "a.py"}, "a " * 4000),
                 ("workbench-1_run_shell", {"command": "cat b.py"}, "b " * 4000),
                 ("read_result", {"result_id": "r1"}, {"text": "c " * 4000}),
                 ("workbench-1_run_shell", {"command": "make test"}, "d " * 4000)])
    keep = context.keeper(msgs, shelf)
    names = [keep(m.parts[0], "text " + str(i)) for i, m in enumerate(msgs[2::2])]
    assert names[:3] == [None] * 3 and names[3] in shelf.items


def test_nothing_is_kept_when_nothing_was_shortened():
    shelf = kept.Shelf()
    msgs = _run([("page", {"n": i}, "p" * 6000) for i in range(17)])
    assert context.make_trimmer(50_000, window=65_536, shelf=shelf)(msgs) == msgs and not shelf.items


def test_pages_and_matches():
    text = "".join(f"line {i}: all fine\n" for i in range(1000))
    text = text.replace("line 700: all fine", "line 700: Disk FAILED")
    p = kept.page(text)
    assert p["characters"] == len(text) and p["text"].endswith("\n") and len(p["text"]) <= kept.PAGE_CHARS
    whole, start = "", 0
    while start is not None:
        p = kept.page(text, start)
        whole, start = whole + p["text"], p.get("next_start")
    assert whole == text
    m = kept.matches(text, "disk failed")
    assert m["found"] == 1 and "Disk FAILED" in m["places"][0]["text"]
    assert kept.matches(text, "smoke")["found"] == 0
    many = kept.matches(text, "fine")
    assert many["found"] == 999 and "more" in many and len(json.dumps(many)) < 2 * kept.PAGE_CHARS


async def test_kept_per_agent_and_conversation_masked_and_expiring(hq, monkeypatch):
    r = hq.runtime.broker.r
    shelf = kept.Shelf()
    rid = shelf.put("lab_config", {"host": "pve1", "password": "hunter2hunter2"}, "password=hunter2hunter2\nport 8006\n")
    await shelf.save(r, "t1", "a1")
    assert not shelf.items
    got = await kept.read(r, "t1", "a1", rid)
    assert "port 8006" in got["text"] and "hunter2" not in str(got) and "masked" in got["note"]
    [listed] = await kept.listing(r, "t1", "a1")
    assert listed["id"] == rid and listed["tool"] == "lab_config" and "hunter2" not in listed["args"]
    assert await kept.read(r, "t1", "a2", rid) is None and await kept.read(r, "t2", "a1", rid) is None
    assert 0 < await r.ttl(f"ahq:kept:t1:a1:{rid}") <= kept.ttl()
    # Full: the oldest go first.
    monkeypatch.setattr(kept, "MAX_ALL", 2500)
    ids = []
    for i in range(3):
        ids.append(shelf.put("page", {"n": i}, f"{i} " + "z" * 1000))
        await shelf.save(r, "t1", "a1")
    assert {x["id"] for x in await kept.listing(r, "t1", "a1")} == set(ids[1:])


async def test_a_run_goes_on_when_results_cant_be_kept():
    class Down:
        async def hgetall(self, *_):
            raise ConnectionError("no Valkey")
    shelf = kept.Shelf()
    shelf.put("page", {}, "text")
    await shelf.save(Down(), "t", "a")  # logged, not raised


SEEN: dict[str, object] = {}


def digger(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Looks things up until its first result is shortened, then searches the kept one."""
    returns = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
    back = [r for r in _tool_returns(messages) if r.tool_name == "read_result"]
    if back:
        SEEN["back"] = back[-1].content
        return ModelResponse(parts=[TextPart("found it")])
    named = next((n for r in returns if isinstance(r.content, str) and (n := re.search(r'read_result\("(\w+)"', r.content))), None)
    if named:
        assert "read_result" in {t.name for t in info.function_tools}
        return ModelResponse(parts=[ToolCallPart("read_result", {"result_id": named[1], "find": "needle"})])
    SEEN["calls"] = int(SEEN.get("calls", 0)) + 1
    assert SEEN["calls"] < 40, "nothing was ever shortened"
    return ModelResponse(parts=[ToolCallPart("job_status", {"job_id": f"j{SEEN['calls']}"})])


SCRIPTS["reads-back"] = digger


async def test_an_agent_reads_back_what_was_shortened(hq, monkeypatch):
    from app import runtime
    SEEN.clear()
    real = runtime.ObservedToolset.call_tool

    async def long_answers(self, name, args, ctx, tool):
        if name == "job_status":
            return f"job {args['job_id']}\n" + "hay " * 1500 + f"needle-{args['job_id']} " + "hay " * 1500
        return await real(self, name, args, ctx, tool)
    monkeypatch.setattr(runtime.ObservedToolset, "call_tool", long_answers)
    await hq.start_worker()
    w = await hq.agent(name="Helper", description="x", model="fake:worker")
    a = await hq.agent(name="Digger", model="fake:reads-back", delegates=[w["id"]], context_window=32_768)
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "dig")
    assert await hq.wait_agent_replies(t["id"], 1) == ["found it"]
    assert SEEN["back"]["found"] == 1 and "needle-j1 " in SEEN["back"]["places"][0]["text"]
