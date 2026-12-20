"""Using a terminal program with real keys (workbench/terminal.py): the try_in_terminal tool,
and the launch check asking whether a program worked with keys was ever tried.

Regression (2026-12-19): a program was sent with its arrow keys broken. Its self-test called the
function that names a key and passed; the loop that reads keys was never run."""

from __future__ import annotations

import importlib
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

WB_DIR = Path(__file__).resolve().parents[2] / "workbench"

# A menu picked with the arrow keys. BROKEN cuts each arrow off one byte early, so Up reads as
# the letter A: the bug that a self-test of name() can't find.
MENU = '''
import os, sys, termios, tty
BROKEN = %s
def name(seq):
    return {"\\x1b[A": "up", "\\x1b[B": "down", "q": "quit"}.get(seq, "")
def keys():
    while True:
        data = os.read(0, 64).decode()
        while data:
            n = (2 if BROKEN else 3) if data[0] == "\\x1b" else 1
            yield name(data[:n]); data = data[n:]
def main():
    old = termios.tcgetattr(0); tty.setraw(0); at = 1
    try:
        while True:
            sys.stdout.write("\\x1b[H\\x1b[2J" + "".join(f"{'>' if i == at else ' '} item {i}\\r\\n" for i in range(3)))
            sys.stdout.flush()
            k = next(source)
            if k == "quit": return
            at = max(0, min(2, at + {"up": -1, "down": 1}.get(k, 0)))
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, old)
source = keys()
if __name__ == "__main__":
    main()
'''


@pytest.fixture
def term(monkeypatch):
    monkeypatch.syspath_prepend(str(WB_DIR))
    sys.modules.pop("terminal", None)
    yield importlib.import_module("terminal")
    sys.modules.pop("terminal", None)


def use(term, tmp_path, src: str, keys: list[str], **kw) -> dict:
    (tmp_path / "menu.py").write_text(src)
    return term.use(f"{sys.executable} menu.py", keys, cwd=tmp_path, env=dict(os.environ), wait=0.3, **kw)


def test_each_key_shows_what_it_did(term, tmp_path):
    r = use(term, tmp_path, MENU % False, ["Up", "Down", "Down", "q"])
    assert "> item 1" in r["screen_at_start"] and r["reads_single_keys"] and not r["moves_by_itself"]
    up, down = r["steps"][0], r["steps"][1]
    assert up["key"] == "Up" and {c["after"] for c in up["changes"]} == {"> item 0", "  item 1"}
    assert {c["after"] for c in down["changes"]} == {"  item 0", "> item 1"}
    assert r["exit_code"] == 0 and not r["still_running"]


def test_a_broken_key_reader_is_plain_to_see(term, tmp_path):
    r = use(term, tmp_path, MENU % True, ["Up", "Down"])
    assert [s["changed_lines"] for s in r["steps"]] == [0, 0] and "> item 1" in r["screen_at_end"]


def test_keys_are_what_a_terminal_sends(term):
    k = term.keystroke
    assert k("Up") == b"\x1b[A" and k("Up", app_cursor=True) == b"\x1bOA"
    assert k("Ctrl+C") == b"\x03" and k("Enter") == b"\r" and k("F5") == b"\x1b[15~" and k("hello") == b"hello"


def test_a_line_based_program_and_one_that_crashes(term, tmp_path):
    r = use(term, tmp_path, "print('Hello ' + input('Name? '))", ["Ann", "Enter"])
    assert "Hello Ann" in r["screen_at_end"] and not r["reads_single_keys"]
    r = use(term, tmp_path, "raise SystemExit('no config')", ["Up"])
    assert r["exit_code"] == 1 and r["not_pressed"] == ["Up"] and "no config" in r["screen_at_end"]


def test_a_screen_that_moves_by_itself_is_said(term, tmp_path):
    src = "import time\nfor i in range(99):\n    print(f'\\x1b[H{i}', end='', flush=True); time.sleep(.1)"
    r = use(term, tmp_path, src, ["Space"])
    assert r["moves_by_itself"] and "may not be the key's doing" in r["note"]


def test_the_screen_as_a_picture_has_its_colours(term):
    import pyte

    s = pyte.Screen(10, 2)
    pyte.ByteStream(s).feed("\x1b[31m█▄\x1b[38;2;255;220;40mA<".encode())
    out = term.svg(s)
    assert out.count('fill="#c50f1f"') == 2 and 'fill="#ffdc28">A<' in out and "&lt;" in out


# A board drawn in raw mode, each row ended with \n alone (\r\n when FIXED), in colour, and a
# goodbye on q. Seen 2026-12-20: the game's rows stepped right; the picture was taken after Quit.
BOARD = '''
import os, sys, termios, tty
FIXED = %s
old = termios.tcgetattr(0); tty.setraw(0)
try:
    end = "\\r\\n" if FIXED else "\\n"
    sys.stdout.write("\\x1b[H\\x1b[2J" + "".join(f"\\x1b[34m#####\\x1b[0m row {i}{end}" for i in range(5)))
    sys.stdout.flush()
    while os.read(0, 8) != b"q":
        pass
finally:
    termios.tcsetattr(0, termios.TCSADRAIN, old)
print("\\x1b[H\\x1b[2JBye")
'''


def test_rows_drawn_with_a_bare_newline_are_called_a_staircase(term, tmp_path):
    r = use(term, tmp_path, BOARD % False, ["x"])
    assert "staircase" in r and "\\r\\n" in r["staircase"]
    assert r["screen_at_start"].splitlines()[1].startswith(" ")  # the second row starts to the right
    r = use(term, tmp_path, BOARD % True, ["x"])
    assert "staircase" not in r and r["screen_at_start"].splitlines()[1].startswith("#####")


def test_a_menu_that_places_its_rows_is_no_staircase(term, tmp_path):
    src = ("import sys, time\nfor i in range(5):\n    sys.stdout.write(f'\\x1b[{i + 1};1Hrow {i}\\n')\n"
           "sys.stdout.flush(); time.sleep(3)")
    assert "staircase" not in use(term, tmp_path, src, ["x"])


def test_the_picture_of_a_program_that_quit_is_its_last_screen(term, tmp_path):
    drawn = []
    real = term._picture
    term._picture = lambda drawing, path: drawn.append(drawing) or real(drawing, path)
    try:
        r = use(term, tmp_path, BOARD % True, ["q"], picture=tmp_path / "p.png")
    finally:
        term._picture = real
    assert r["exit_code"] == 0 and "Bye" in r["screen_at_end"]
    assert "row 4" in r["last_screen_while_running"] and "last screen before it ended" in r["picture_of"]
    assert ">r<" in drawn[0] and ">B<" not in drawn[0]
    assert (tmp_path / "p.png").exists() == bool(shutil.which("rsvg-convert"))


# -- the launch check -------------------------------------------------------------------------


@pytest.fixture
def check(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(WB_DIR))
    for m in ("launch_check", "terminal"):
        sys.modules.pop(m, None)
    lc, space = importlib.import_module("launch_check"), tmp_path / "work" / "chats" / "c1"
    space.mkdir(parents=True)

    async def run(send: str) -> dict:
        return await lc.check(space / send, workspace=space, work=tmp_path / "work", env=dict(os.environ),
                              python=Path(sys.executable), cache=tmp_path / "cache", seconds=1.5)
    yield space, run, lambda: sys.modules["terminal"].tried(tmp_path / "cache", space)
    for m in ("launch_check", "terminal"):
        sys.modules.pop(m, None)


async def test_a_program_worked_with_keys_has_to_have_been_tried(check):
    space, run, tried = check
    (space / "menu.py").write_text(MENU % False)
    r = await run("menu.py")
    assert r["status"] == "passed" and r["untried"]
    tried()
    assert "untried" not in await run("menu.py")
    os.utime(space / "menu.py", (time.time() + 5,) * 2)  # changed since
    assert (await run("menu.py"))["untried"]


async def test_other_programs_are_left_alone(check):
    space, run, _ = check
    (space / "report.py").write_text("def main():\n    print(input('Name? '))\nif __name__ == '__main__':\n    main()")
    assert "untried" not in await run("report.py")


def test_source_that_reads_keys_is_known_in_several_languages(check, tmp_path):
    t = sys.modules["terminal"]
    for n, code in (("a.go", "old, err := term.MakeRaw(fd)"), ("a.rs", "use crossterm::event;"), ("a.py", "import curses"),
                    ("a.js", "process.stdin.setRawMode(true)"), ("a.cs", "Console.ReadKey(true)")):
        d = tmp_path / n.replace(".", "_")
        d.mkdir()
        (d / n).write_text(code)
        assert t.reads_keys(d, set()), n
    assert not t.reads_keys(WB_DIR.parent / "docs", set())
