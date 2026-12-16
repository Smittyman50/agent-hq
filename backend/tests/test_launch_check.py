"""The launch check (workbench/launch_check.py): a program about to be sent is built and
started first, for every system it has code for.

Regression (2026-12-16): a Go game with 34 passing self-tests died at once on Windows with
"invalid console handle", while the same code started fine on Linux.
"""

from __future__ import annotations

import importlib
import os
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

WB_DIR = Path(__file__).resolve().parents[2] / "workbench"


@pytest.fixture
def lc(monkeypatch):
    monkeypatch.syspath_prepend(str(WB_DIR))
    sys.modules.pop("launch_check", None)
    yield importlib.import_module("launch_check")
    sys.modules.pop("launch_check", None)


@pytest.fixture
def check(lc, tmp_path):
    async def run(files: dict[str, str | bytes], send: str, seconds: float = 1.5) -> dict:
        space = tmp_path / "work" / "chats" / "c1"
        for name, content in files.items():
            p = space / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content.encode() if isinstance(content, str) else content)
        return await lc.check(space / send, workspace=space, work=tmp_path / "work", env=dict(os.environ),
                              python=Path(sys.executable), cache=tmp_path / "cache", seconds=seconds)
    return run


def zipped(tmp_path, files: dict[str, str]) -> bytes:
    p = tmp_path / "z.zip"
    with zipfile.ZipFile(p, "w") as z:
        for n, c in files.items():
            z.writestr(n, c)
    return p.read_bytes()


GUARD = "\nif __name__ == '__main__':\n    main()\n"


async def test_a_program_that_keeps_running_passes(check, tmp_path):
    r = await check({"game.py": "def main():\n    input('press enter')" + GUARD}, "game.py")
    assert r["status"] == "passed" and r["program"] == "game.py"
    assert r["targets"] == [{"target": "Linux", "status": "passed", "detail": "started and kept running", "output": ""}]
    assert not list((tmp_path / "work" / ".launch").iterdir())  # nothing left behind


async def test_it_runs_in_a_real_terminal(check):
    src = ("import os, sys\ndef main():\n    open('/dev/tty').close()\n"
           "    sys.exit(0 if sys.stdin.isatty() and os.get_terminal_size().columns == 100 else 7)" + GUARD)
    assert (await check({"t.py": src}, "t.py"))["status"] == "passed"


async def test_a_crash_fails_with_its_output(check):
    r = await check({"a.py": "def main():\n    raise OSError('invalid console handle')" + GUARD}, "a.py")
    (t,) = r["targets"]
    assert r["status"] == "failed" and t["detail"] == "stopped with exit code 1"
    assert "invalid console handle" in t["output"] and "\x1b" not in t["output"]


async def test_asking_for_arguments_is_starting(check):
    src = "import argparse\ndef main():\n    p = argparse.ArgumentParser(); p.add_argument('file'); p.parse_args()" + GUARD
    r = await check({"a.py": src}, "a.py")
    assert r["status"] == "passed" and "arguments" in r["targets"][0]["detail"]


async def test_windows_only_python_is_unchecked_not_failed(check):
    r = await check({"a.py": "import msvcrt\ndef main(): pass" + GUARD}, "a.py")
    assert r["status"] == "unchecked"


async def test_windows_code_in_python_is_never_hidden_by_a_linux_pass(check):
    r = await check({"a.py": "def main():\n    try:\n        import msvcrt\n    except ImportError: pass" + GUARD}, "a.py")
    assert r["status"] == "unchecked"
    assert [(t["target"], t["status"]) for t in r["targets"]] == [("Linux", "passed"), ("Windows", "unchecked")]


async def test_the_archive_itself_is_what_starts(check, tmp_path):
    """A file left out of the zip shows, though the project on the workbench is complete."""
    main = "import engine\ndef main(): engine.go()" + GUARD
    files = {"game/main.py": main, "game/engine.py": "def go(): pass\n"}
    r = await check({**files, "game.zip": zipped(tmp_path, {"main.py": main})}, "game.zip")
    assert r["status"] == "failed" and "No module named 'engine'" in r["targets"][0]["output"]
    r = await check({"ok.zip": zipped(tmp_path, files)}, "ok.zip")
    assert r["status"] == "passed"


async def test_files_that_are_not_programs(check, tmp_path):
    assert (await check({"a.md": "# hi"}, "a.md"))["status"] == "none"
    assert (await check({"m/x.py": "def f(): pass", "m/y.py": "1"}, "m/x.py"))["status"] == "none"  # a module
    assert (await check({"d.zip": zipped(tmp_path, {"a.csv": "1,2"})}, "d.zip"))["status"] == "none"
    r = await check({"bad.zip": b"not a zip"}, "bad.zip")
    assert r["status"] == "failed" and "can't be opened" in r["targets"][0]["detail"]


async def test_several_programs_are_unchecked(check, tmp_path):
    z = zipped(tmp_path, {"a.py": "def main(): 1" + GUARD, "b.py": "def main(): 1" + GUARD})
    r = await check({"two.zip": z}, "two.zip")
    assert r["status"] == "unchecked" and "a.py, b.py" in r["targets"][0]["detail"]


async def test_archives_cannot_write_outside(check, tmp_path):
    space = tmp_path / "work" / "chats" / "c1"
    space.mkdir(parents=True)
    (tmp_path / "evil").write_text("x")
    with tarfile.open(space / "e.tar.gz", "w:gz") as t:
        t.add(tmp_path / "evil", arcname="../../../../escaped.py")
    r = await check({}, "e.tar.gz")
    assert r["status"] == "failed" and not (tmp_path / "escaped.py").exists()


async def test_one_project_is_started_once(check, lc, monkeypatch):
    runs = []
    real = lc.launch
    monkeypatch.setattr(lc, "launch", lambda *a, **k: runs.append(1) or real(*a, **k))
    src = {"a.py": "def main(): pass" + GUARD}
    await check(src, "a.py")
    await check(src, "a.py")
    assert len(runs) == 1
    await check({"a.py": src["a.py"] + "# changed\n"}, "a.py")
    assert len(runs) == 2


def test_which_go_projects_are_for_windows_too(lc, tmp_path):
    def wants(name, src="package main\n"):
        p = tmp_path / name
        p.write_text(src)
        return lc.go_wants_windows([p])

    assert wants("input_windows.go") and wants("input_windows_amd64.go")
    assert wants("a.go", "//go:build windows && amd64\n\npackage main\n")
    assert wants("b.go", 'package main\nvar w = runtime.GOOS == "windows"\n')
    assert not wants("input_posix.go", "//go:build !windows\n\npackage main\n")
    assert not wants("input_windows_test.go") and not wants("main.go")


async def test_go_is_started_on_every_system_it_is_for(check, lc, monkeypatch):
    """The 2026-12-16 bug: fine on Linux, dead on Windows. Needs no Go or Wine."""
    built = []

    def build(argv, cwd, env):
        if argv[1] == "list":
            return True, str(cwd)
        built.append(env["GOOS"])
        Path(argv[argv.index("-o") + 1]).write_bytes(b"MZ")
        return True, ""

    monkeypatch.setattr(lc, "build", build)
    monkeypatch.setattr(lc.Bench, "wine_ready", lambda self: "")
    monkeypatch.setattr(lc.Bench, "wine_stop", lambda self: None)
    monkeypatch.setattr(lc, "launch", lambda argv, *a: (1, b"input error: invalid console handle")
                        if argv[0] == "wine" else (None, b""))
    files = {"g/go.mod": "module g\n", "g/main.go": "package main\n", "g/input_windows.go": "package main\n"}
    r = await check(files, "g/main.go")
    assert built == ["linux", "windows"] and r["status"] == "failed" and r["program"] == "g"
    assert [(t["target"], t["status"]) for t in r["targets"]] == [("Linux", "passed"), ("Windows", "failed")]
    monkeypatch.setattr(lc.Bench, "wine_ready", lambda self: "this workbench's image has no Wine")
    lc._cache.clear()
    r = await check(files, "g/main.go")
    assert r["status"] == "unchecked"  # a Linux pass doesn't hide it


@pytest.mark.skipif(shutil.which("go") is None, reason="Go isn't installed (it is in the workbench image)")
async def test_a_real_go_build(check):
    good = {"g/go.mod": "module g\n\ngo 1.21\n", "g/main.go": "package main\nfunc main() { select {} }\n"}
    bad = {"b/go.mod": "module b\n\ngo 1.21\n", "b/main.go": "package main\nfunc main() { nope() }\n"}
    r = await check(good, "g/main.go")
    assert r["targets"][0]["status"] in ("passed", "failed")  # select{} alone is a deadlock panic
    r = await check(bad, "b/main.go")
    assert r["status"] == "failed" and r["targets"][0]["detail"] == "doesn't build" and "nope" in r["targets"][0]["output"]
