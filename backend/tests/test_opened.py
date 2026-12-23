"""The pages an agent opened, kept by Agent HQ and added to its result when the agent
doesn't list them (app/opened.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from pydantic_ai import ModelResponse, TextPart, ToolCallPart

from app import nextactions, opened
from app.models import JobKind, Role

from .conftest import SCRIPTS, _instructions
from .test_next_actions import PLAN, _first_prompt, _last_prompt, _result, planning_on  # noqa: F401
from .test_send_now import _returns

SEEN: dict[str, list] = {}
NEWS = "https://news.example.com/274094/water-utility-hackers.htm"


async def forgetful(messages, info):
    """Seen 2026-12-17: steps that open pages and answer in plain text, and a final result
    that lists only some of them."""
    rules, first = _instructions(messages), _first_prompt(messages)
    if rules.startswith("You plan next actions for"):
        return ModelResponse(parts=[TextPart(PLAN if "in steps" in first else "DIRECT")])
    if first.startswith("[Next actions: step") or "in steps" not in first:
        n = first.split("step ", 1)[1].split(" ", 1)[0] if first.startswith("[Next") else "1"
        if not _returns(messages):
            url = NEWS if n == "1" else f"https://www.other.example.com/{n}" + ("/blocked" if n == "3" else "")
            return ModelResponse(parts=[ToolCallPart("pages_fetch_page", {"url": url})])
        return ModelResponse(parts=[TextPart("100 utilities hit (Example News, Dec 9)")])
    SEEN.setdefault("final", []).append(_last_prompt(messages))
    return _result(info, "done", "100 utilities hit (Example News, Dec 9)", "",
                   [{"url": "http://other.example.com/2/", "title": "Two", "supports": "the second fact"}])
forgetful.plans = True

SCRIPTS["forgetful"] = forgetful


async def loner(messages, info):
    """Does everything itself, in one run: reads two pages and links one."""
    got = _returns(messages)
    if len(got) < 2:
        return ModelResponse(parts=[ToolCallPart("pages_fetch_page", {"url": f"https://www.solo.example.com/{len(got)}"})])
    return ModelResponse(parts=[TextPart("It's up 4% ([Solo](https://solo.example.com/0)).")])


async def chief(messages, info):
    """Reads a page, has its team look into it (in the background if asked), and answers."""
    got, last = _returns(messages), _last_prompt(messages)
    if "[Background job" in last:
        return ModelResponse(parts=[TextPart(f"Scout says 100 utilities were hit: {NEWS}.")])
    if not got:
        return ModelResponse(parts=[ToolCallPart("pages_fetch_page", {"url": "https://chief.example.com/own"})])
    if len(got) == 1:
        return ModelResponse(parts=[ToolCallPart("delegate", {
            "agent_name": "Scout", "task": "look into it", "background": "in the background" in last})])
    return ModelResponse(parts=[TextPart("It's underway." if "background" in last else f"100 utilities, see {NEWS}.")])


SCRIPTS.update({"loner": loner, "chief": chief})


@pytest.fixture(autouse=True)
def fresh():
    SEEN.clear()


async def _server(hq) -> dict:
    return (await hq.http.post("/api/tool-servers", json={
        "name": "pages", "transport": "stdio", "command": sys.executable,
        "args": [str(Path(__file__).with_name("pages_mcp_server.py"))], "approval_rules": {}})).json()


async def _research(hq, ask: str):
    await hq.start_worker()
    srv = await _server(hq)
    w = await hq.agent(name="Scout", model="fake:forgetful", description="researcher",
                       tool_server_ids=[srv["id"]])
    boss = await hq.agent(name="Duke", model="fake:boss", delegates=[w["id"]])
    t = await hq.thread(boss["id"])
    await hq.say(t["id"], ask)
    await hq.wait_agent_replies(t["id"], 1)
    return next(j for j in hq.jobs() if j.kind == JobKind.task)


async def test_pages_no_step_listed_reach_the_delegator(hq, planning_on):  # noqa: F811
    task = await _research(hq, "get the team to look into it in steps")
    listed, added = task.result["sources"]
    assert listed["supports"] == "the second fact" and listed["url"] == "http://other.example.com/2/"
    assert added == {"url": NEWS, "title": "Water utility hackers hit devices",
                     "date_shown": "2026-12-09", "supports": opened.NOT_LISTED}
    # Its last run was shown them first, so it could have listed them; the blocked page never.
    [final] = SEEN["final"]
    assert "Pages the steps opened without listing them" in final and NEWS in final
    assert "put it in your sources" in final and "blocked" not in final


async def test_a_task_done_in_one_run_gets_them_too(hq):
    task = await _research(hq, "get the team to look into it")
    assert [(s["url"], s["supports"]) for s in task.result["sources"]] == [(NEWS, opened.NOT_LISTED)]


def test_a_lead_with_its_own_plan_is_shown_them():
    plan = {"steps": [{"n": 1, "status": "done", "title": "Look", "summary": "x"}], "opened": [
        {"url": NEWS, "title": "Hackers", "date_shown": "2026-12-09"}], "stopped_because": ""}
    assert NEWS in nextactions.final_prompt("r", plan, worker=False)
    del plan["opened"]  # a plan saved before this version
    assert "without listing them" not in nextactions.final_prompt("r", plan, worker=False)


def page(tool, args, result):
    return opened.from_call(tool, args, result)


def test_what_counts_as_a_page():
    ok = {"url": NEWS, "title": "T", "text": "words"}
    assert page("fetch_page", {"url": NEWS}, ok)["url"] == NEWS
    assert page("web_fetch_page", {"url": NEWS}, json.dumps(ok))["title"] == "T"
    # Other tool servers' readers, whose results are plain text or other shapes.
    for other in ("fetch", "web_fetch", "firecrawl_scrape", "read_url", "jina_read_webpage", "get_page"):
        assert page(other, {"url": NEWS}, "Contents of the page")["url"] == NEWS, other
    assert page("fetch", {"url": NEWS}, [{"type": "text", "text": "words"}])["url"] == NEWS
    for not_one in ("fetch_feed", "get_weather", "search_web", "browser_take_screenshot", "prefetch"):
        assert page(not_one, {"url": NEWS}, "words") is None, not_one
    assert page("fetch", {"url": NEWS}, "<error>Failed to fetch: status code 403</error>") is None
    assert page("fetch_page", {"url": NEWS}, {"error": "403"}) is None
    assert page("fetch_page", {"url": NEWS}, {"error": ""}) is None
    assert page("fetch_page", {"url": NEWS}, {**ok, "text": "  "}) is None
    assert page("fetch_page", {"url": NEWS}, "Refused: the user said no") is None
    assert page("search_web", {"query": "x"}, {"results": [ok]}) is None
    for lab in ("http://192.168.3.34/x", "http://gitgard.home.arpa:3000/x", "http://localhost/x", "file:///etc/x"):
        assert page("fetch_page", {"url": lab}, {**ok, "url": lab}) is None


def test_a_notice_or_a_page_of_script_was_not_read():
    # Other tool servers' readers may hand these over as if they were pages.
    script = "(()=>{var e=1;function q(e){return !!(e&&t)}window.x=q;})();" * 40
    for text in ("JavaScript is disabled. In order to continue, enable JavaScript.", script):
        assert opened.from_call("fetch_page", {"url": NEWS}, {"url": NEWS, "text": text}) is None
    article = "The function of the committee is to report. " * 30 + "Sites need care when JavaScript is disabled."
    code = "To add two numbers, write this:\n\ndef add(a, b):\n    return a + b\n\nThe function returns the sum. " * 6
    for text in (article, code):
        assert opened.from_call("fetch_page", {"url": NEWS}, {"url": NEWS, "text": text})["url"] == NEWS


def test_pages_opened_in_a_browser():
    def shown(url, title):
        return f"### Page state\n- Page URL: {url}\n- Page Title: {title}\n- Page Snapshot: ..."
    got = page("browser_navigate", {"url": NEWS}, shown(NEWS, "Hackers hit devices"))
    assert (got["url"], got["title"]) == (NEWS, "Hackers hit devices")
    assert page("browser_navigate", {"url": NEWS}, shown(NEWS, "Just a moment...")) is None
    assert page("browser_navigate", {"url": NEWS}, shown(NEWS, "")) is None
    assert page("browser_click", {"target": "e3"}, shown(NEWS, "Hackers hit devices"))["url"] == NEWS  # by a link
    s = "https://www.google.com/search?q=x"
    assert page("browser_navigate", {"url": s}, shown(s, "x - Google Search")) is None


def test_one_entry_per_page_however_it_is_written():
    pages: list[dict] = []
    for url in ("https://www.a.example.com/x/", "http://a.example.com/x#part", "https://a.example.com/y?id=2"):
        opened.add(pages, {"url": url, "title": ""})
    assert len(pages) == 2
    assert [p["url"] for p in opened.unlisted(pages, [{"url": "a.example.com/x"}])] == ["https://a.example.com/y?id=2"]
    # Listed by the address it was asked for, which sent it on to another.
    moved = opened.from_call("fetch_page", {"url": "https://sho.example.com/1"}, {"url": NEWS, "title": "T", "text": "x"})
    assert opened.unlisted([moved], [{"url": "https://sho.example.com/1"}]) == []
    assert len(opened.unlisted([{"url": f"https://a.example.com/{n}"} for n in range(99)], [])) == opened.MAX


# --------------------------------------------------------------------------- under an answer


def _answer(hq, t: str, text: str):
    return next(m for m in hq.messages(t) if m.role == Role.agent and text in m.content)


async def test_an_agent_that_does_it_all_itself_gets_the_list(hq):
    """No lead, no delegate, no plan: the pages still show under its answer."""
    await hq.start_worker()
    srv = await _server(hq)
    a = await hq.agent(name="Solo", model="fake:loner", tool_server_ids=[srv["id"]])
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "what's the price?")
    await hq.wait_agent_replies(t["id"], 1)
    assert _answer(hq, t["id"], "up 4%").meta["pages"] == [
        {"url": f"https://www.solo.example.com/{n}", "title": "Water utility hackers hit devices",
         "date": "2026-12-09", "linked": n == 0} for n in (0, 1)]


@pytest.mark.parametrize("ask", ["look into it", "look into it in the background"])
async def test_a_leads_answer_lists_its_teams_pages_too(hq, ask):
    await hq.start_worker()
    srv = await _server(hq)
    w = await hq.agent(name="Scout", model="fake:forgetful", description="researcher", tool_server_ids=[srv["id"]])
    d = await hq.agent(name="Duke", model="fake:chief", delegates=[w["id"]], tool_server_ids=[srv["id"]])
    t = await hq.thread(d["id"])
    await hq.say(t["id"], ask)
    background = "background" in ask
    await hq.wait_agent_replies(t["id"], 2 if background else 1)
    pages = _answer(hq, t["id"], "100 utilities").meta["pages"]
    scouts = {"url": NEWS, "by": "Scout", "linked": True}
    assert scouts.items() <= pages[-1].items()
    if background:  # the first answer had only its own; the report back has what Scout read
        assert len(pages) == 1
        assert [p["url"] for p in _answer(hq, t["id"], "underway").meta["pages"]][0] == "https://chief.example.com/own"
    else:
        assert [(p["url"], p.get("by"), p["linked"]) for p in pages] == [
            ("https://chief.example.com/own", None, False), (NEWS, "Scout", True)]


async def test_an_answer_with_no_pages_has_no_list(hq):
    await hq.start_worker()
    a = await hq.agent(name="Solo", model="fake:boss")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "hi")
    await hq.wait_agent_replies(t["id"], 1)
    assert "pages" not in _answer(hq, t["id"], "I have no team").meta


def test_links_in_an_answer():
    text = ("See [it](https://www.a.example.com/x_(y)), **https://b.example.com/z**. Or <http://c.example.com/q?id=1>, "
            "| https://d.example.com/t |")
    assert opened.links(text) == {"a.example.com/x_(y)", "b.example.com/z", "c.example.com/q?id=1", "d.example.com/t"}
    assert "a.example.com/x" not in opened.links("https://a.example.com/xy")
