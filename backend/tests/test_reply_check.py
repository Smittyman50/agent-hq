"""A reply compared with the notes and what was read before it goes out (app/reply_check.py)."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest
from pydantic_ai import ModelResponse, TextPart, ThinkingPart, ToolCallPart

from app import reply_check as rc
from app.config import reload_settings
from app.models import AgentDef, JobKind, Role
from app.runtime import Runtime

from .conftest import SCRIPTS, _instructions, _last_prompt
from .test_next_actions import PLAN, _first_prompt, _result
from .test_send_now import _returns

STRIKE = ("Officials gave no comment. Earlier, Example News identified the three as officers and, citing a "
          "U.S. official, reported that U.S. forces had carried out the attack.")
READ = [{"source": "https://news.example.com/strike (2026-12-22)", "text": STRIKE},
        {"source": "https://ships.example.com/hormuz", "text": "He said the waterway's shipping activity had been "
         "restored to around 80% of normal levels, crediting the navy."}]
REPLY = ("**Bottom line:** There has been no direct U.S. strike in the past two days.\n\n- The secretary said traffic is "
         "80% below normal levels.\n- Brent settled at $90.61, and analyst Jane Fakename expects $120.")


# --------------------------------------------------------------------------- what counts

def test_a_finding_counts_only_when_both_quotes_are_real():
    answer = """<think>WRONG | not this | x | y</think>
WRONG | There has been no direct U.S. strike in the past two days | An official says there was one | "citing a U.S. official, reported that U.S. forces had carried out the attack"
- WRONG | The secretary said traffic is 80% below normal levels. | He said restored | shipping activity had been restored to around 80% of normal levels
WRONG | The secretary said oil is cheap | Not in the reply | restored to around 80% of normal levels
WRONG | Brent settled at $90.61 | Made up | Brent settled at $85.00 on Monday, the agency said
Some closing words."""
    found = rc.findings(answer, REPLY, READ, "")
    assert [(f["kind"], f["source"]) for f in found] == [("wrong", READ[0]["source"]), ("wrong", READ[1]["source"])]
    assert rc.findings("OK", REPLY, READ, "") == []


def test_two_quotes_given_as_one_still_count():
    line = ("WRONG | The secretary said traffic is 80% below normal levels | Not his | \"the waterway's shipping activity had been "
            "restored to around 80%\" / \"citing a U.S. official, reported that U.S. forces\" / \"something nobody ever wrote\"")
    (f,) = rc.findings(line, REPLY, READ, "")
    assert READ[0]["source"] in f["source"] and READ[1]["source"] in f["source"] and "nobody ever" not in f["quote"]


def test_what_only_a_note_says_comes_with_the_source():
    # Seen while building this: a wrong note "corrected" a claim that was right.
    line = "WRONG | The secretary said traffic is 80% below normal levels | The note differs | traffic fell by half since the spring"
    note = "traffic fell by half since the spring"
    (f,) = rc.findings(line, REPLY, READ, note)
    assert f["kind"] == "note" and f["near"][0]["source"] == READ[1]["source"]
    back = rc.nudge([f], [])
    assert "The note may be what's wrong" in back and "restored to around 80%" in back
    assert rc.findings(line, REPLY, [], note)[0]["near"] == []  # nothing else is left after a restart


def test_unsupported_needs_a_figure_or_name_found_nowhere():
    line = "UNSUPPORTED | Brent settled at $90.61, and analyst Jane Fakename expects $120. | No such analyst"
    known = READ + [{"source": "s", "text": "Brent settled at $90.61."}]
    assert set(rc.findings(line, REPLY, known, "")[0]["missing"]) == {"120", "Jane", "Fakename"}
    assert rc.findings(line, REPLY, known, "Jane Fakename sees $120 oil") == []  # it was in the notes
    assert rc.findings(line, REPLY, known, "", "The user: Jane Fakename says 120") == []  # or in the chat


@pytest.mark.parametrize("text,wrong", [
    ("hit on Sunday Dec 21", ["Sunday Dec 21"]), ("hit on Sunday, December 20th", []), ("Monday Dec 21, 2026", []),
    ("**Tuesday**, 21 December", ["Tuesday, 21 December"]), ("Thurs Jan 7", []), ("Sunday, December 21, 2025", []),
    ("Friday Feb 30", []), ("the sun may 5 times", []), ("it sat in mar 3 days", []), ("open Monday to Friday", []), ("Dec 21", []),
])
def test_weekdays(text, wrong):
    assert [f["claim"] for f in rc.weekdays(text, date(2026, 12, 22))] == wrong


# --------------------------------------------------------------------------- what is compared

def test_what_is_kept_of_a_tool_result():
    read: list[dict] = []
    page = {"url": "https://news.example.com/a", "title": "A", "text": "One.\n\nTwo.", "published": "2026-12-22"}
    rc.keep(read, "web_fetch_page", {"url": page["url"]}, page)
    rc.keep(read, "web_fetch_page", {"url": page["url"]}, page)  # once
    rc.keep(read, "note", {"text": "x"}, {"saved": True})  # bookkeeping isn't a finding
    rc.keep(read, "search_web", {"query": "q"}, {"results": [{"title": "T", "snippet": "S"}, {"title": "U", "snippet": "V"}]})
    rc.keep(read, "lab_node_status", {"node": "pve1"}, "load 0.4, 3 VMs running")
    assert [e["source"].split(" ")[0] for e in read] == ["https://news.example.com/a", "search_web", "lab_node_status"]
    assert "2026-12-22" in read[0]["source"] and "Two." in read[0]["text"]
    assert "title: T · snippet: S\ntitle: U · snippet: V" in read[1]["text"]


def test_a_large_read_is_cut_to_what_the_reply_is_about():
    filler = [{"source": f"https://other.example.com/{i}", "text": f"Gardening tip {i}. " * 200} for i in range(40)]
    shown = rc.choose(REPLY, [*filler, *READ], 6000)
    assert sum(len(d["text"]) for d in shown) <= 6000
    assert {READ[0]["source"], READ[1]["source"]} <= {d["source"] for d in shown}
    text = rc.prompt("r", REPLY, [*filler, *READ], "", 6000)
    line = next(x for x in text.partition("Where to look")[2].splitlines() if x.startswith("- The secretary said traffic"))
    n = line.split(" : P")[1].split(",")[0]
    assert f"P{n}: He said the waterway's shipping" in text  # each claim with where to look
    assert rc.room(4096) == rc.MIN_SHOWN and rc.room(1_000_000) == rc.MAX_SHOWN


def test_pages_none_of_which_are_linked():
    pages = [{"url": "https://news.example.com/a", "title": "A"}, {"url": "https://news.example.com/b", "title": "B"}]
    assert rc.unlinked(REPLY, pages) == pages
    assert rc.unlinked(REPLY + " [A](https://www.news.example.com/a/)", pages) == []
    assert rc.unlinked("Yes, it's up.", pages) == [] and rc.unlinked(REPLY, []) == []
    assert "https://news.example.com/b" in rc.nudge([], pages) and rc.nudge([], []) == ""


# --------------------------------------------------------------------------- in a run

SEEN: dict[str, list] = {}
WRONG_REPLY = "The water utility report was read in full. " * 6 + "It says nothing at all about any devices. https://news.example.com/x"
RIGHT_REPLY = "Water utility hackers hit devices, says the report (https://news.example.com/x)."


def reporter(answer: str, *, planned: bool = False):
    """Reads a page, notes it, and writes a reply the page contradicts; fixes it when told."""
    async def fn(messages, info):
        rules, first = _instructions(messages), _first_prompt(messages)
        if rules.startswith("You check a draft reply"):
            SEEN.setdefault("checks", []).append(_last_prompt(messages))
            if answer == "THINKS" and len(SEEN["checks"]) == 1:  # on and on, until it's cut off
                return ModelResponse(parts=[ThinkingPart("Let me see. " * 50)], finish_reason="length")
            if answer == "THINKS":
                return ModelResponse(parts=[TextPart(FOUND)])
            if answer == "BREAK":
                raise RuntimeError("the model server went away")
            return ModelResponse(parts=[TextPart(answer)])
        if rules.startswith("You plan next actions for"):
            return ModelResponse(parts=[TextPart(PLAN if planned else "DIRECT")])
        retry = next((str(p.content) for p in messages[-1].parts
                      if "these claims don't match" in str(getattr(p, "content", ""))), None)
        in_step = first.startswith("[Next actions: step")
        if retry is not None:
            SEEN.setdefault("sent_back", []).append(retry)
            text = RIGHT_REPLY
        elif not _returns(messages) and (in_step or not planned):
            return ModelResponse(parts=[ToolCallPart("pages_fetch_page", {"url": "https://news.example.com/x"}),
                                        ToolCallPart("note", {"text": "Hackers hit devices, Sunday Dec 21 2026"})])
        else:
            SEEN.setdefault("prompts", []).append(_last_prompt(messages))
            SEEN.setdefault("tools", []).extend(_returns(messages))
            text = "Read it." if in_step else WRONG_REPLY
        if info.output_tools and not in_step:
            return _result(info, "done", text)
        return ModelResponse(parts=[TextPart(text)])
    fn.plans = True
    return fn


FOUND = ("WRONG | It says nothing at all about any devices | The title says they were hit | "
         "Water utility hackers hit devices")
SCRIPTS.update({"rc-found": reporter(FOUND), "rc-ok": reporter("OK"), "rc-broken": reporter("BREAK"), "rc-thinks": reporter("THINKS"),
                "rc-planned": reporter(FOUND, planned=True)})


@pytest.fixture
def checking(monkeypatch, hq):
    SEEN.clear()
    monkeypatch.setenv("AHQ_CHECK_REPLIES", "1")
    monkeypatch.setenv("AHQ_NEXT_ACTIONS", "1")
    reload_settings()
    yield
    monkeypatch.setenv("AHQ_CHECK_REPLIES", "0")
    monkeypatch.setenv("AHQ_NEXT_ACTIONS", "0")
    reload_settings()


async def _pages(hq) -> str:
    return (await hq.http.post("/api/tool-servers", json={
        "name": "pages", "transport": "stdio", "command": sys.executable,
        "args": [str(Path(__file__).with_name("pages_mcp_server.py"))], "approval_rules": {}})).json()["id"]


async def _ask(hq, script: str):
    await hq.start_worker()
    a = await hq.agent(name="Reader", model=f"fake:{script}", tool_server_ids=[await _pages(hq)], memory_enabled=False)
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "what does the water utility report say about devices?")
    return t, await hq.wait_agent_replies(t["id"], 1, timeout=40)


@pytest.mark.parametrize("script", ["rc-found", "rc-planned"])
async def test_a_claim_what_was_read_contradicts_goes_back_once(hq, checking, script):
    t, replies = await _ask(hq, script)
    assert replies == [RIGHT_REPLY]
    assert len(SEEN["checks"]) == 1 and len(SEEN["sent_back"]) == 1  # steps aren't checked, nor the fixed reply
    assert "Water utility hackers hit devices" in SEEN["checks"][0] and "It says nothing at all" in SEEN["checks"][0]
    back = SEEN["sent_back"][0]
    assert "The title says they were hit" in back and "https://news.example.com/x" in back and "same length" in back
    if script == "rc-planned":
        assert "Your notes from the steps" in SEEN["prompts"][-1] and "Hackers hit devices" in SEEN["prompts"][-1]


async def test_a_note_with_the_wrong_weekday_says_so(hq, checking):
    await _ask(hq, "rc-ok")
    assert "December 21, 2026 is a Monday" in str(SEEN["tools"])


@pytest.mark.parametrize("script", ["rc-ok", "rc-broken"])
async def test_nothing_found_or_a_check_that_fails_leaves_the_reply(hq, checking, script):
    _, replies = await _ask(hq, script)
    assert replies == [WRONG_REPLY.strip()] and SEEN["checks"] and "sent_back" not in SEEN


async def test_a_check_that_thinks_too_long_is_asked_without(hq, checking, monkeypatch):
    levels, planning_model = [], Runtime._planning_model

    async def noting(self, agent, level=None, most=None):
        if most:
            levels.append((level, most))
        return await planning_model(self, agent, level, most)
    monkeypatch.setattr(Runtime, "_planning_model", noting)
    _, replies = await _ask(hq, "rc-thinks")
    assert replies == [RIGHT_REPLY] and len(SEEN["checks"]) == 2 and len(SEEN["sent_back"]) == 1
    assert levels == [("low", rc.MOST_TOKENS), ("off", rc.MOST_TOKENS)]


async def test_how_much_a_check_may_write(hq):
    """Limited on a server of yours, where one can think for minutes; never above the agent's own limit."""
    ids = {}
    for name, body in {"box": {"kind": "openai_compatible", "base_url": "http://box.test/v1"},
                       "cloud": {"kind": "openai", "api_key": "x"}}.items():
        r = await hq.http.post("/api/providers", json={"name": name, **body})
        assert r.status_code == 201, r.text
        ids[name] = r.json()["id"]

    async def most(provider: str, limit: int | None, asked: int | None = rc.MOST_TOKENS):
        a = AgentDef(name="x", provider_id=ids[provider], model="m", max_output_tokens=limit)
        _, settings = await hq.runtime._planning_model(a, "low", asked)
        return (settings or {}).get("max_tokens")
    assert await most("box", None) == await most("box", 32768) == rc.MOST_TOKENS
    assert await most("box", 512) == 512
    assert await most("box", 32768, None) == 32768  # plans keep the agent's own
    assert await most("cloud", None) is None and await most("cloud", 9000) == 9000


async def test_off_or_nothing_read_costs_no_request(hq, checking, monkeypatch):
    monkeypatch.setenv("AHQ_CHECK_REPLIES", "0")
    reload_settings()
    _, replies = await _ask(hq, "rc-found")
    assert replies == [WRONG_REPLY.strip()] and "checks" not in SEEN
    assert not rc.worth_it(REPLY, [], "") and not rc.worth_it("Done.", READ, "") and rc.worth_it(REPLY, READ, "")


async def test_a_delegates_result_is_checked_before_the_lead_gets_it(hq, checking):
    await hq.start_worker()
    scout = await hq.agent(name="Scout", model="fake:rc-found", tool_server_ids=[await _pages(hq)], memory_enabled=False)
    lead = await hq.agent(name="Lead", model="fake:boss", delegates=[scout["id"]], memory_enabled=False)
    t = await hq.thread(lead["id"])
    await hq.say(t["id"], "have the team read the water utility report")
    assert await hq.wait_agent_replies(t["id"], 1, timeout=40) == [f"Report: {RIGHT_REPLY}"]
