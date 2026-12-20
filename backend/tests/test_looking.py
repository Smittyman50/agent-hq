"""Looking at what was made: look_at_file, and a step judged by eye that nobody looked at.

Regression (2026-12-19): a step to verify pictures made them, counted their pixels by colour and
reported that they looked right. Nobody had looked. Here it's a chart in a report."""

from __future__ import annotations

import base64
import io
import sys
from pathlib import Path

import pytest
from PIL import Image
from pydantic_ai import ModelResponse, TextPart, ToolCallPart

from app import approvals, attachments as att
from app.runtime import unseen_check

from .conftest import SCRIPTS, _instructions
from .test_attachments import png
from .test_next_actions import _first_prompt, _result, planning_on  # noqa: F401

WB_DIR = Path(__file__).resolve().parents[2] / "workbench"
SEEN: dict = {}
PLAN = """BRIEF: A sales chart for the board.
ASKS:
a. A chart of sales
b. Readable from the back of a room
1. Draw the chart | chart.png. Done when: the picture shows three labelled bars, none cut off | covers: a, b
2. Write the note | two lines. Done when: it names the best month | covers: a"""


@pytest.mark.parametrize("check,by_eye", [
    ("the chart shows three labelled bars, none cut off", True),
    ("the page looks like the old brochure", True),
    ("the screenshot matches, with no overlapping text", True),
    ("every price has its source", False), ("cargo test passes", False), ("the docker image builds", False),
    ("the service answers on port 443", False), ("the page shows the new version number", False), ("the result lists every host", False)])
def test_which_checks_are_made_by_eye(check, by_eye):
    task = f"Make it. Done when: {check}"
    assert bool(unseen_check(task, "Done, it passes.", looked=False, can_see=True)) is by_eye
    assert unseen_check(task, "Done, it passes.", looked=True, can_see=True) is None


def test_saying_nobody_looked_is_fine_and_without_eyes_its_the_only_way():
    task = "Draw it. Done when: it looks like the sketch"
    assert unseen_check(task, "Made it; nobody has looked at it yet.", looked=False, can_see=False) is None
    assert "no way to see pictures" in unseen_check(task, "It looks right.", looked=False, can_see=False)
    assert unseen_check("Draw what it looks like", "ok", looked=False, can_see=True) is None  # no check to go by


def test_a_pdf_page_or_picture_can_be_looked_at_and_nothing_else():
    from fpdf import FPDF

    pdf = FPDF()
    for _ in range(2):
        pdf.add_page()
    data = bytes(pdf.output())
    with Image.open(io.BytesIO(att.image_png(att.picture("r.pdf", data, 2)))) as im:
        assert im.width > 300
    with pytest.raises(att.AttachmentError, match="has 2 pages"):
        att.picture("r.pdf", data, 3)
    with pytest.raises(att.AttachmentError, match="Turn it into a PNG"):
        att.picture("notes.md", b"# hi")


def test_a_new_tool_follows_the_rule_of_the_one_it_is_like():
    meta = {approvals.META_KEY: "ask", approvals.LIKE_KEY: "run_shell"}
    mode = lambda rules: approvals.mode_for(rules, "try_in_terminal", meta)  # noqa: E731
    assert mode({"run_shell": "allow"}) == "allow" and mode({"run_shell": "block", "*": "allow"}) == "block"
    assert mode({"run_shell": "allow", "try_in_terminal": "ask"}) == "ask" and mode({}) == "ask"


def analyst(messages, info):
    """Draws a chart and reports it as right without looking, until it's sent back."""
    rules, first = _instructions(messages), _first_prompt(messages)
    if rules.startswith("You plan next actions for"):
        return ModelResponse(parts=[TextPart(PLAN)])
    if not first.startswith("[Next actions: step"):
        SEEN["final"] = first
        return ModelResponse(parts=[TextPart("Here it is.")])
    if "Your step now: 2" in first:
        return _result(info, "done", "Wrote it")
    SEEN["rules"] = rules
    parts = [p for m in messages for p in m.parts]
    done = {p.tool_name: p.content for p in parts if p.part_kind == "tool-return"}
    if "bench_run_python" not in done:
        code = f"import base64; open('chart.png','wb').write(base64.b64decode('{base64.b64encode(png()).decode()}'))"
        return ModelResponse(parts=[ToolCallPart("bench_run_python", {"code": code})])
    if "look_at_file" in done:
        SEEN["saw"] = done["look_at_file"]
        return _result(info, "done", "Looked: it's red")
    if any("you haven't looked at anything" in str(getattr(p, "content", "")) for p in parts):
        return ModelResponse(parts=[ToolCallPart("look_at_file", {"path": "chart.png", "question": "What colour?"})])
    SEEN["claimed"] = SEEN.get("claimed", 0) + 1
    return _result(info, "done", "All three bars confirmed by pixel count")


analyst.plans = True
SCRIPTS["analyst"] = analyst


async def test_a_step_judged_by_eye_is_looked_at_before_its_done(hq, planning_on, tmp_path):  # noqa: F811
    SEEN.clear()
    await hq.start_worker()
    launch = ("import sys; sys.path.insert(0, %r); import workbench_mcp as w; "
              "w.WORK.mkdir(parents=True, exist_ok=True); w.ensure_venv(); w.mcp.run()") % str(WB_DIR)
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": "bench", "transport": "stdio", "command": sys.executable, "args": ["-c", launch],
        "env": {"WORKBENCH_DIR": str(tmp_path / "bench")}, "approval_rules": {"run_python": "allow"}})).json()
    a = await hq.agent(name="Scribe", model="fake:analyst", vision_model="fake:eyes", tool_server_ids=[srv["id"]])
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "Make a sales chart for the board")
    assert await hq.wait_agent_replies(t["id"], 1, timeout=90) == ["Here it is."]
    assert SEEN["claimed"] == 1 and SEEN["saw"] == "red" and "look_at_file" in SEEN["rules"]
    assert "Looked: it's red" in SEEN["final"] and "b. Readable from the back of a room" in SEEN["final"]
