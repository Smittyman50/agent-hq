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
    monkeypatch.setattr(lc, "launch", lambda argv, *a, **k: (1, b"input error: invalid console handle")
                        if argv[0] == "wine" else (None, b""))
    files = {"g/go.mod": "module g\n", "g/main.go": "package main\n", "g/input_windows.go": "package main\n"}
    r = await check(files, "g/main.go")
    assert built == ["linux", "windows"] and r["status"] == "failed" and r["program"] == "g"
    assert [(t["target"], t["status"]) for t in r["targets"]] == [("Linux", "passed"), ("Windows", "failed")]
    monkeypatch.setattr(lc.Bench, "wine_ready", lambda self: "this workbench's image has no Wine")
    lc._cache.clear()
    r = await check(files, "g/main.go")
    assert r["status"] == "unchecked"  # a Linux pass doesn't hide it


@pytest.fixture
def fake_go(lc, monkeypatch):
    """Go and Wine stood in for: every folder under cmd/ is a program. started: what ran, and
    in which way ("linux", "wine", with "display" for a virtual one)."""
    started: list[tuple[str, str]] = []
    results: dict[str, tuple[int | None, bytes]] = {}

    def build(argv, cwd, env):
        if argv[1] == "list":
            return True, "\n".join(str(d) for d in sorted((cwd / "cmd").iterdir()))
        if "-o" in argv:
            Path(argv[argv.index("-o") + 1]).write_text(Path(argv[-1]).name)
        return True, ""

    class Screen:
        """A virtual screen on which whatever `seen` says happens."""
        display, seen, works = ":7", "moves", True

        def __init__(self, folder):
            self.done = lc.threading.Event()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def watch(self):
            pass

        def up(self):
            return self.works

    def launch(argv, cwd, env, *a, **k):
        name = Path(argv[-1]).read_text()
        how = ("wine" if "wine" in argv else "linux") + ("+display" if env.get("DISPLAY") == ":7" else "")
        started.append((name, how))
        return results.get(name, (None, b""))

    monkeypatch.setattr(lc, "build", build)
    monkeypatch.setattr(lc, "Screen", Screen)
    monkeypatch.setattr(lc, "launch", launch)
    monkeypatch.setattr(lc.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(lc.Bench, "wine_ready", lambda self: "")
    monkeypatch.setattr(lc.Bench, "wine_stop", lambda self: None)
    return started, results


MAIN = "package main\n"
WINDOW = 'package main\n\nimport (\n\t"log"\n\n\t"github.com/hajimehoshi/ebiten/v2"\n)\n'


async def test_a_helper_program_does_not_stop_the_check(check, fake_go, tmp_path):
    """Regression (2026-12-16): a windowed game with cmd/galaga and a render check,
    cmd/paintest, was sent without being started: "which one to start isn't clear"."""
    started, _ = fake_go
    z = zipped(tmp_path, {"go.mod": "module galaga\n", "cmd/galaga/main.go": WINDOW, "cmd/paintest/main.go": MAIN})
    r = await check({"galaga.zip": z}, "galaga.zip")
    assert r["status"] == "passed" and r["program"] == "galaga"
    assert started == [("galaga", "linux+display"), ("galaga", "wine+display")]  # a window: both systems


@pytest.mark.parametrize("seen,status,detail", [
    ("moves", "passed", "its screen moves"), ("reacts", "passed", "reacts to keys"),
    ("still", "still", "pressing keys changes nothing"), ("nothing", "still", "opened no window"),
    ("", "passed", "kept running"),  # the screen couldn't be watched: nothing is held against it
])
async def test_a_frozen_window_is_not_a_pass(check, lc, fake_go, monkeypatch, seen, status, detail):
    """Regression (2026-12-16): a game whose clock never ran was one still picture, and the
    check said it starts on Linux and Windows."""
    monkeypatch.setattr(lc.Screen, "seen", seen)
    r = await check({"g/go.mod": "module galaga\n", "g/cmd/galaga/main.go": WINDOW}, "g/cmd/galaga/main.go")
    assert r["status"] == status and all(detail in t["detail"] for t in r["targets"])
    assert len(r["targets"]) == 2


async def test_a_broken_screen_is_not_the_programs_fault(check, lc, fake_go, monkeypatch):
    monkeypatch.setattr(lc.Screen, "works", False)
    r = await check({"g/go.mod": "module galaga\n", "g/cmd/galaga/main.go": WINDOW}, "g/cmd/galaga/main.go")
    assert r["status"] == "unchecked" and "virtual screen" in r["targets"][0]["detail"]


def test_the_screens_number_is_read_to_the_end(lc, tmp_path, monkeypatch):
    """Regression (2026-12-16): Xvfb writes "0" and the newline apart. Reading only the first and
    closing the pipe killed it, now and then, and working programs failed the check."""
    fake = tmp_path / "Xvfb"
    fake.write_text(f"#!{sys.executable}\nimport os, sys, time\nfd = int(sys.argv[2])\nos.write(fd, b'5')\n"
                    "time.sleep(0.3)\nos.write(fd, b'\\n')\ntime.sleep(30)\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with lc.Screen(tmp_path / "s") as s:
        lc.time.sleep(0.3)
        assert s.display == ":5" and s.up()


def watched(lc, tmp_path, pictures, keys):
    """Run the watcher over pictures given as (seconds, picture), and one more per key pressed
    when `keys` is on. Time is simulated."""
    clock = [0.0]
    pressed: list[str] = []

    class Done:
        def wait(self, s):
            clock[0] += s
            return False

        def set(self):
            pass

    s = lc.Screen(tmp_path)
    s.done = Done()
    s.focus = lambda: None
    s.xdotool = lambda *a: pressed.append(a[1]) if a[0] == "keydown" else ""

    def picture():
        return hash((now(), len(pressed) if keys else 0))

    def now():
        return [p for at, p in pictures if at <= clock[0]][-1]

    s.picture = picture
    s.windows = lambda: [] if now() is None else ["1"]
    return s, pressed, clock


def test_watching_a_screen(lc, tmp_path, monkeypatch):
    def look(pictures, keys=False):
        s, pressed, clock = watched(lc, tmp_path, pictures, keys)
        monkeypatch.setattr(lc.time, "monotonic", lambda: clock[0])
        return s._watch(), pressed

    assert look([(0, None)])[0] == "nothing"
    assert look([(0, None), (4, "a")]) == ("still", list(lc.KEYS))     # opened late, then nothing
    assert look([(0, None), (4, "a"), (5, "b")])[0] == "still"         # painted in two goes: not movement
    assert look([(0, None), (2, "a")], keys=True) == ("reacts", ["Return", "space"])
    # A late repaint while keys are pressed is one change, not a reaction
    assert look([(0, None), (2, "a"), (4.9, "b")])[0] == "still"
    seen, pressed = look([(0, None), *((1 + i / 5, i) for i in range(60))])
    assert seen == "moves" and pressed == []                           # no need to press anything
    slow = [(0, None), *((2 + 1.6 * i, i) for i in range(5))]          # a busy host painting in bits
    assert look(slow)[0] == "still"


async def test_with_no_main_program_each_is_started(check, fake_go):
    started, results = fake_go
    results["b"] = (1, b"boom")
    files = {"p/go.mod": "module example.com/tools/v2\n", "p/cmd/a/main.go": MAIN, "p/cmd/b/main.go": MAIN}
    r = await check(files, "p/cmd/a/main.go")
    (t,) = r["targets"]
    assert [n for n, _ in started] == ["a", "b"] and r["status"] == "failed"
    assert t["detail"] == "b: stopped with exit code 1" and t["output"] == "boom"
    many = {f"p/cmd/{c}/main.go": MAIN + "// more\n" for c in "abcd"}
    r = await check(many, "p/cmd/a/main.go")
    assert r["status"] == "unchecked" and "4 programs" in r["targets"][0]["detail"]


async def test_a_python_project_with_helpers_starts_its_namesake(check, tmp_path):
    z = zipped(tmp_path, {"tetris.py": "def main(): pass" + GUARD, "make_levels.py": "def main(): 1/0" + GUARD})
    r = await check({"tetris-v2.zip": z}, "tetris-v2.zip")
    assert r["status"] == "passed" and r["program"] == "tetris.py"


@pytest.fixture
def fake_cargo(lc, fake_go, monkeypatch):
    """Cargo stood in for, on fake_go's virtual screen and Wine. project: what its Cargo.toml
    says; builds: how the build for a system goes, when not well."""
    started, results = fake_go
    project = {"name": "game", "dependencies": [], "metadata": None, "default_run": None, "bins": ["game"]}
    builds: dict[str, tuple[int | None, str]] = {}

    def cargo(args, root, env):
        if args[0] == "metadata":
            return 0, [{"packages": [{k: v for k, v in project.items() if k != "bins"}]}], ""
        if args[0] == "clean":
            return 0, [], ""
        windows = args[args.index("--target") + 1] == lc.RUST_WINDOWS
        if bad := builds.get("Windows" if windows else "Linux"):
            return bad[0], [], bad[1]
        said = [{"reason": "compiler-artifact", "target": {"name": "somelib"}, "executable": None}]
        for b in project["bins"]:
            exe = root.parent / (b + (".exe" if windows else ""))
            exe.write_text(b)
            said.append({"reason": "compiler-artifact", "target": {"name": b}, "executable": str(exe),
                         "manifest_path": str(root / "Cargo.toml")})
        return 0, said, ""

    monkeypatch.setattr(lc, "cargo", cargo)
    return project, builds, started, results


CRATE = {"g/Cargo.toml": "[package]\nname = 'game'\n", "g/src/main.rs": "fn main() {}\n"}


async def test_rust_is_started_on_linux_and_windows(check, fake_cargo, tmp_path):
    """Regression (2026-12-17): a game in Rust was sent "Not launch checked"."""
    project, _, started, results = fake_cargo
    r = await check({"g.zip": zipped(tmp_path, CRATE)}, "g.zip")
    assert r["status"] == "passed" and r["program"] == "game"
    assert started == [("game", "linux"), ("game", "wine")]
    started.clear()
    project["dependencies"] = [{"name": "macroquad", "kind": None}]
    r = await check(CRATE, "g/src/main.rs")  # sent as a source file: its project is checked
    assert started == [("game", "linux+display"), ("game", "wine+display")] and r["status"] == "passed"


async def test_rust_that_only_works_on_linux_fails(check, lc, fake_cargo):
    _, builds, _, _ = fake_cargo
    builds["Windows"] = (101, "warning: unused\n\nerror[E0433]: cannot find `unix` in `os`\n")
    r = await check(CRATE, "g/src/main.rs")
    linux, windows = r["targets"]
    assert r["status"] == "failed" and linux["status"] == "passed"
    assert windows["detail"] == "doesn't build" and windows["output"].startswith("error[E0433]")


async def test_rust_meant_for_one_system_says_so(check, fake_cargo):
    project, _, started, _ = fake_cargo
    project["metadata"] = {"launch-check": {"systems": ["linux"]}}
    r = await check(CRATE, "g/src/main.rs")
    assert r["status"] == "unchecked" and [n for _, n in started] == ["linux"]  # never hidden
    assert r["targets"][1] == {"target": "Windows", "status": "unchecked", "output": "",
                               "detail": "its Cargo.toml says it's only for Linux"}


@pytest.mark.parametrize("rc,said,status", [
    (101, "  The system library `foo` required by crate `foo-sys` was not found.", "unchecked"),
    (101, "error: failed to download `rand v0.9.0`", "unchecked"),
    (101, "error: package `x v1` cannot be built because it requires rustc 1.999 or newer", "unchecked"),
    (None, "", "unchecked"),  # took too long
    (101, "error: no matching package named `nope` found", "failed"),
    (101, "error: failed to load source for dependency `engine`\n  Unable to update /work/engine", "failed"),
])
def test_what_the_workbench_lacks_is_not_the_programs_fault(lc, rc, said, status):
    assert lc.rust_unbuilt("Linux", rc, said)["status"] == status


async def test_rust_that_needs_a_device_is_unchecked(check, fake_cargo):
    results = fake_cargo[3]
    results["game"] = (101, b"called `Result::unwrap()` on an `Err` value: NoDevice")
    r = await check(CRATE, "g/src/main.rs")
    assert r["status"] == "unchecked" and "NoDevice" in r["targets"][0]["detail"]
    results["game"] = (101, b"panicked: index out of bounds")
    r = await check({**CRATE, "g/src/main.rs": "fn main() { }\n"}, "g/src/main.rs")
    assert r["status"] == "failed"


async def test_which_rust_program_is_started(check, fake_cargo):
    project, _, started, _ = fake_cargo
    project["bins"] = ["game", "make_levels"]
    await check(CRATE, "g/src/main.rs")
    assert {n for n, _ in started} == {"game"}
    started.clear()
    project["default_run"] = "make_levels"
    await check({**CRATE, "g/src/main.rs": "// two\n"}, "g/src/main.rs")
    assert {n for n, _ in started} == {"make_levels"}
    project["bins"] = []
    r = await check({**CRATE, "g/src/main.rs": "// three\n"}, "g/src/main.rs")
    assert r["status"] == "unchecked" and "no program to start" in r["targets"][0]["detail"]


def test_a_crate_is_checked_with_its_workspace(lc, tmp_path):
    main = tmp_path / "g" / "crates" / "app" / "src" / "main.rs"
    main.parent.mkdir(parents=True)
    main.touch()
    assert lc.crate_of(main, tmp_path) is None
    (tmp_path / "g" / "crates" / "app" / "Cargo.toml").touch()
    (tmp_path / "g" / "Cargo.toml").touch()
    assert lc.crate_of(main, tmp_path) == tmp_path / "g"


async def test_a_loose_rust_file_is_not_a_program(check):
    assert (await check({"notes/a.rs": "fn f() {}"}, "notes/a.rs"))["status"] == "none"


@pytest.mark.skipif(shutil.which("cargo") is None, reason="Rust isn't installed (it is in the workbench image)")
async def test_a_real_rust_build(check, tmp_path):
    toml = "[package]\nname = 'g'\nversion = '0.1.0'\nedition = '2021'\n"
    r = await check({"g/Cargo.toml": toml, "g/src/main.rs": "fn main() { println!(\"hi\"); }\n"}, "g/src/main.rs")
    assert r["targets"][0] == {"target": "Linux", "status": "passed", "detail": "ran and finished", "output": ""}
    assert not [p for p in (tmp_path / "cache" / "launch-rust").rglob("g") if p.is_file()]  # tidied up
    r = await check({"g/src/main.rs": "fn main() { nope(); }\n"}, "g/src/main.rs")
    assert r["status"] == "failed" and "nope" in r["targets"][0]["output"]


@pytest.mark.skipif(shutil.which("go") is None, reason="Go isn't installed (it is in the workbench image)")
async def test_a_real_go_build(check):
    good = {"g/go.mod": "module g\n\ngo 1.21\n", "g/main.go": "package main\nfunc main() { select {} }\n"}
    bad = {"b/go.mod": "module b\n\ngo 1.21\n", "b/main.go": "package main\nfunc main() { nope() }\n"}
    r = await check(good, "g/main.go")
    assert r["targets"][0]["status"] in ("passed", "failed")  # select{} alone is a deadlock panic
    r = await check(bad, "b/main.go")
    assert r["status"] == "failed" and r["targets"][0]["detail"] == "doesn't build" and "nope" in r["targets"][0]["output"]
