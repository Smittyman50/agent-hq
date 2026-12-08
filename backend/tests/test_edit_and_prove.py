"""The workbench's edit_file tool, and the check that code changes get run before 'done'."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart

from app.runtime import _SAYS_UNTESTED, untested_changes

WB = Path(__file__).resolve().parents[2] / "workbench"


@pytest.fixture
def wb(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_DIR", str(tmp_path))
    monkeypatch.syspath_prepend(str(WB))
    sys.modules.pop("workbench_mcp", None)
    mod = importlib.import_module("workbench_mcp")
    call = lambda name: getattr(getattr(mod, name), "fn", getattr(mod, name))  # noqa: E731
    return tmp_path, call


def test_edit_replaces_one_exact_match(wb):
    root, t = wb
    (root / "game.py").write_text("def look():\n    print('dark')\n\ndef go():\n    pass\n")
    out = t("edit_file")("game.py", "    print('dark')", "    print('A dim cave.')")
    assert "replaced 1 occurrence" in out and "A dim cave." in out
    assert (root / "game.py").read_text().count("A dim cave.") == 1


def test_edit_refuses_ambiguous_and_missing_text(wb):
    root, t = wb
    (root / "a.py").write_text("x = 1\nx = 1\n    def handle(cmd):\n")
    with pytest.raises(ValueError, match="occurs 2 times"):
        t("edit_file")("a.py", "x = 1", "x = 2")
    assert "replaced 2 occurrences" in t("edit_file")("a.py", "x = 1", "x = 2", replace_all=True)
    # Indentation off on a line that's there once: matched, and the new text shifted.
    out = t("edit_file")("a.py", "        def handle(cmd):", "        def handle(command):")
    assert "indentation corrected" in out and "\n    def handle(command):" in (root / "a.py").read_text()
    with pytest.raises(ValueError, match="doesn't exist"):
        t("edit_file")("missing.py", "a", "b")


def test_read_file_line_range(wb):
    root, t = wb
    (root / "big.py").write_text("\n".join(f"line {i}" for i in range(1, 101)))
    out = t("read_file")("big.py", start_line=10, end_line=12)
    assert out.splitlines() == ["   10  line 10", "   11  line 11", "   12  line 12", "[lines 10-12 of 100]"]


def _turn(*calls):
    msgs = [ModelRequest(parts=[UserPromptPart("build it")])]
    for k, (name, args) in enumerate(calls):
        msgs.append(ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=f"c{k}")]))
        msgs.append(ModelRequest(parts=[ToolReturnPart(name, "ok", tool_call_id=f"c{k}")]))
    return msgs


def test_changes_after_the_last_run_count_as_untested():
    assert untested_changes(_turn(("workbench-2_write_file", {"path": "game.py", "content": "x"}))) == ["game.py"]
    ran = _turn(("workbench-2_edit_file", {"path": "game.py", "old_text": "a", "new_text": "b"}),
                ("workbench-2_run_shell", {"command": "python -m unittest"}))
    assert untested_changes(ran) == []
    again = ran + _turn(("workbench-2_edit_file", {"path": "parser.py", "old_text": "a", "new_text": "b"}))[1:]
    assert untested_changes(again) == ["parser.py"]
    assert untested_changes(_turn(("workbench-2_write_file", {"path": "README.md", "content": "x"}))) == []
    # Only this turn counts: changes run in an earlier turn don't.
    earlier = _turn(("workbench-2_write_file", {"path": "game.py", "content": "x"}))
    assert untested_changes(earlier + [ModelRequest(parts=[UserPromptPart("thanks")])]) == []


def test_a_reply_may_say_it_could_not_test():
    assert _SAYS_UNTESTED.search("Tested: not testable here: needs the LAN")
    assert _SAYS_UNTESTED.search("I couldn't run it in the workbench.")
    assert not _SAYS_UNTESTED.search("Tested: python -m unittest, 4 passed")


def test_tool_traces_with_pydantic_arguments_are_json_safe():
    from pydantic import BaseModel

    from app.runtime import _json_safe

    class Planned(BaseModel):
        role: str
        est_minutes: int

    assert _json_safe([{"tool": "request_subagents", "args": {"subagents": [Planned(role="Feed reader", est_minutes=5)]}}]) == \
        [{"tool": "request_subagents", "args": {"subagents": [{"role": "Feed reader", "est_minutes": 5}]}}]


def test_a_missed_edit_shows_the_line_that_differs(wb):
    # 2026-12-07: edits written from memory of a trimmed read; the hint must show the
    # file's real lines, lined up, and say which one differs.
    root, t = wb
    (root / "schema.py").write_text(
        "import x\n\n\nclass _Base(BaseModel):\n"
        "    model_config = ConfigDict(extra=\"forbid\", str_strip_whitespace=True)\n\n"
        "    id: str\n    name: str\n")
    old = "class _Base(BaseModel):\n    model_config = ConfigDict(extra=\"forbid\")\n\n    id: str\n"
    with pytest.raises(ValueError) as e:
        t("edit_file")("schema.py", old, "x")
    msg = str(e.value)
    assert "Line 2 of your old_text differs from line 5 of the file" in msg
    assert "str_strip_whitespace=True" in msg and "    7      id: str" in msg


def test_an_edit_off_only_in_indentation_still_applies(wb):
    # 2026-12-08: a block copied four spaces too deep, and a first line with four spaces
    # too many, from read_file's numbered lines; each cost a failed call and a retry.
    root, t = wb
    (root / "test_render.py").write_text(
        "@pytest.mark.parametrize('state', ['a'])\n"
        "def test_draw(fake, state):\n"
        "    game = Game(seed=1)\n"
        "    if state:\n"
        "        game.state = state\n"
        "    bottom = fake.get(0)\n"
        "    assert 'x' in bottom\n")
    # The whole block four spaces too deep: new_text comes back four spaces shallower.
    out = t("edit_file")("test_render.py",
                         "        bottom = fake.get(0)\n        assert 'x' in bottom",
                         "        bottom = fake.get(1)\n        assert 'y' in bottom")
    assert "indentation corrected" in out
    text = (root / "test_render.py").read_text()
    assert "    bottom = fake.get(1)\n    assert 'y' in bottom\n" in text
    # Only the first line too deep, the rest right.
    out = t("edit_file")("test_render.py",
                         "    def test_draw(fake, state):\n    game = Game(seed=1)",
                         "    def test_draw(fake, state, seed):\n    game = Game(seed=seed)")
    text = (root / "test_render.py").read_text()
    assert "\ndef test_draw(fake, state, seed):\n    game = Game(seed=seed)\n" in text
    compile(text, "test_render.py", "exec")


def test_a_missed_edit_spots_indentation_and_line_numbers(wb):
    root, t = wb
    (root / "m.py").write_text("class Link(BaseModel):\n    id: str\n    name: str\n")
    # Lines shifted by different amounts: not one shift, so no guess; the hint says why.
    with pytest.raises(ValueError, match="in its indentation"):
        t("edit_file")("m.py", "class Link(BaseModel):\n        id: str\n  name: str", "x")
    # A shift that would break the Python file: refused.
    (root / "n.py").write_text("def f():\n    if a:\n        b()\n    c()\n")
    with pytest.raises(ValueError):
        t("edit_file")("n.py", "        if a:\n            b()", "if a:\nb()")
    assert (root / "n.py").read_text() == "def f():\n    if a:\n        b()\n    c()\n"
    with pytest.raises(ValueError, match="leave the numbers"):
        t("edit_file")("m.py", "    1  class Link(BaseModel):\n    2      id: str", "x")


def test_a_long_file_is_capped_and_comes_with_an_outline(wb):
    # 2026-12-07: max_chars=50000 pulled a 43,000-character file into one call.
    root, t = wb
    body = "".join(f"def f{i}():\n" + "    x = 1\n" * 30 for i in range(200))
    (root / "big.py").write_text(body)
    out = t("read_file")("big.py", max_chars=50000)
    assert len(out) < 24000 + 8000  # capped, outline included
    assert "Read the rest with start_line and end_line" in out
    assert "Outline (line: definition):" in out and "    1  def f0():" in out and "def f79():" in out
    small = t("read_file")("big.py", start_line=32, end_line=33)
    assert small.startswith("   32  def f1():")
