"""The workbench MCP server: run code, files, saved scripts, confinement, timeouts."""

from __future__ import annotations

import asyncio
import importlib
import shutil
import sys
import time
from pathlib import Path

import pytest

WB_DIR = Path(__file__).resolve().parents[2] / "workbench"


@pytest.fixture(scope="module")
def wb(tmp_path_factory):
    work = tmp_path_factory.mktemp("work")
    mp = pytest.MonkeyPatch()
    mp.setenv("WORKBENCH_DIR", str(work))
    mp.syspath_prepend(str(WB_DIR))
    sys.modules.pop("workbench_mcp", None)
    mod = importlib.import_module("workbench_mcp")
    mod.ensure_venv()
    yield mod
    mp.undo()
    sys.modules.pop("workbench_mcp", None)


async def test_run_python_in_its_own_venv_and_workspace(wb):
    r = await wb.run_python("import sys, os; print(sys.prefix); print(os.getcwd()); open('out.txt','w').write('hi')")
    assert r["exit_code"] == 0 and not r["timed_out"]
    prefix, cwd = r["stdout"].split()
    assert prefix == str(wb.VENV) and cwd == str(wb.WORK)
    assert wb.read_file("out.txt") == "hi"


async def test_errors_and_timeouts(wb):
    r = await wb.run_python("raise SystemExit('boom')")
    assert r["exit_code"] == 1 and "boom" in r["stderr"]
    started = time.monotonic()
    r = await wb.run_shell("sleep 30 & sleep 30; echo never", timeout=1)
    assert r["timed_out"] and r["exit_code"] is None and time.monotonic() - started < 10


async def test_output_is_capped(wb, monkeypatch):
    monkeypatch.setattr(wb, "MAX_OUTPUT", 1000)
    r = await wb.run_python("print('x' * 50000)")
    assert len(r["stdout"]) < 1200 and "characters cut" in r["stdout"]


def test_files_stay_inside_the_workspace(wb):
    assert "wrote" in wb.write_file("notes/a.md", "# hello")
    assert "notes/" in wb.list_files() and any(f.startswith("notes/a.md") for f in wb.list_files())
    for bad in ("../escape.txt", "/etc/passwd", "notes/../../x"):
        with pytest.raises(ValueError):
            wb.read_file(bad)
        with pytest.raises(ValueError):
            wb.write_file(bad, "x")
        with pytest.raises(ValueError):
            wb.edit_file(bad, "a", "b")


async def test_saved_scripts_are_reusable_tools(wb):
    code = "import json, os\nargs = json.loads(os.environ['ARGS'])\nprint(args['a'] * args['b'])"
    wb.save_script("multiply", "Multiplies a and b", code, arguments="a: number, b: number")
    assert wb.list_scripts()["multiply"]["description"] == "Multiplies a and b"
    r = await wb.run_script("multiply", {"a": 6, "b": 7})
    assert r["stdout"].strip() == "42"
    with pytest.raises(ValueError):
        wb.save_script("Bad Name!", "x", "print(1)")
    with pytest.raises(ValueError):
        await wb.run_script("nope")


async def test_pip_install_rejects_non_package_arguments(wb):
    with pytest.raises(ValueError):
        await wb.pip_install(["requests; rm -rf /"])


async def test_code_tools_ask_for_approval_by_default(wb):
    from fastmcp import Client

    async with Client(wb.mcp) as c:
        tools = {t.name: (t.meta or {}).get("agent_hq/approval") for t in await c.list_tools()}
    assert tools["run_python"] == tools["run_shell"] == tools["pip_install"] == tools["run_script"] == "ask"
    assert tools["add_dependency"] == "ask"
    assert tools["read_file"] == tools["write_file"] == tools["edit_file"] == tools["list_files"] == "allow"



async def test_the_shell_has_the_venv_on_path(wb):
    # 2026-12-07: bash -l reset PATH, so pytest was "command not found" and python was
    # the system one.
    r = await wb.run_shell("command -v python; command -v pip")
    assert r["exit_code"] == 0
    assert all(line.startswith(str(wb.VENV)) for line in r["stdout"].split())


async def test_every_tool_reads_a_path_the_same_way(wb, monkeypatch):
    # 2026-12-08: the project was made with the shell at /work/desktop; the file tools read
    # /work/desktop as the chat's own folder, so edit_file couldn't find the files and
    # write_file made copies the shell didn't see.
    monkeypatch.setattr(wb, "_chat", lambda: "c1")
    ws = wb.WORK / "chats" / "c1"
    r = await wb.run_shell(f"mkdir -p {wb.WORK}/desktop && echo 'x = 1' > {wb.WORK}/desktop/config.py")
    assert r["exit_code"] == 0
    proj = str(wb.WORK / "desktop")
    assert any(f.endswith("config.py  (6 bytes)") for f in wb.list_files(proj))
    assert wb.read_file(f"{proj}/config.py") == "x = 1\n"
    assert "replaced 1 occurrence" in wb.edit_file(f"{proj}/config.py", "x = 1", "x = 2")
    assert "wrote" in wb.write_file(f"{proj}/main.py", "print('hi')")
    r = await wb.run_shell(f"cat {proj}/config.py {proj}/main.py")
    assert r["stdout"] == "x = 2\nprint('hi')"                         # the shell sees the same files
    assert not (ws / "desktop").exists()                                # and no copies in the chat folder
    # Relative paths are the chat's workspace, in every tool.
    assert "wrote" in wb.write_file("app/main.py", "print('ws')")
    assert (ws / "app" / "main.py").read_text() == "print('ws')"
    r = await wb.run_shell("echo $WORKSPACE; pwd; cat app/main.py")
    assert r["stdout"].split() == [str(ws), str(ws), "print('ws')"]
    # A missing file says where relative paths go.
    with pytest.raises(ValueError, match="Relative paths are relative to your workspace"):
        wb.edit_file("desktop/config.py", "x", "y")
    with pytest.raises(ValueError, match="doesn't exist"):
        wb.list_files("nope")
    with pytest.raises(ValueError, match="outside the workbench"):
        wb.read_file("/etc/passwd")


async def test_go_and_rust_caches_are_shared_by_every_chat(wb, monkeypatch):
    # HOME is the chat's folder, so without these Cargo and Go would keep a cache per chat
    # and download every crate and module again in each one.
    cache = wb.WORK / ".cache"
    want = [str(cache / "cargo"), str(cache / "go"), str(cache / "go" / "pkg" / "mod"), str(cache / "go-build")]
    for chat in ("c1", "c2"):
        monkeypatch.setattr(wb, "_chat", lambda chat=chat: chat)
        r = await wb.run_shell("echo $CARGO_HOME; echo $GOPATH; echo $GOMODCACHE; echo $GOCACHE; echo $HOME")
        assert r["stdout"].split() == [*want, str(wb.WORK / "chats" / chat)]


async def test_cutting_a_call_off_ends_what_it_started(wb, monkeypatch, tmp_path):
    """Stop and Send now cancel the call. The command used to run on, for up to 30 minutes."""
    monkeypatch.setattr(wb, "_chat", lambda: "cut")
    mark = tmp_path / "still-here"
    call = asyncio.create_task(wb.run_shell(f"(sleep 1; touch {mark}) & wait"))  # a child of the shell, too
    await asyncio.sleep(0.4)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await asyncio.sleep(1.2)
    assert not mark.exists()


async def test_running_code_may_be_interrupted_and_installing_may_not(wb):
    meta = {t.name: (t.meta or {}) for t in await wb.mcp.list_tools()}
    assert {n for n, m in meta.items() if m.get("agent_hq/interrupt") == "ok"} == {
        "run_python", "run_shell", "run_script", "try_in_terminal"}
    assert meta["try_in_terminal"]["agent_hq/approval_like"] == "run_shell"
    assert meta["run_shell"]["agent_hq/approval"] == "ask"


async def test_go_builds_its_temporary_programs_where_they_can_run(wb, monkeypatch):
    # 2026-12-15: /tmp is noexec on a workbench, so go test failed with "fork/exec
    # /tmp/go-build.../galactica.test: permission denied" until the agent worked around it.
    monkeypatch.setattr(wb, "_chat", lambda: "c1")
    r = await wb.run_shell("echo $GOTMPDIR; test -d $GOTMPDIR && echo made")
    assert r["stdout"].split() == [str(wb.WORK / ".cache" / "go-tmp"), "made"]


def test_the_venv_starts_with_pytest_from_the_image(wb, monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(wb.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setattr(wb, "WHEELS", tmp_path / "none")
    wb.ensure_venv()
    assert not ran  # not the workbench image: nothing to install from
    monkeypatch.setattr(wb, "WHEELS", tmp_path)
    wb.ensure_venv()
    assert len(ran) == 1 and "--no-index" in ran[0] and ran[0][-1] == "pytest"

    def fails(argv, **kw):
        raise wb.subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(wb.subprocess, "run", fails)
    wb.ensure_venv()  # the workbench still starts
    there = wb.VENV / "bin" / "pytest"
    there.touch()
    try:
        wb.ensure_venv()  # already there (the agent's own): left alone, so nothing fails
    finally:
        there.unlink()


async def test_add_dependency_checks_its_arguments(wb, monkeypatch):
    monkeypatch.setattr(wb, "_chat", lambda: "deps")
    with pytest.raises(ValueError, match="rust or go"):
        await wb.add_dependency("python", ["requests"])
    for bad in (["serde; rm -rf /"], ["--locked"], ["a b"], []):
        with pytest.raises(ValueError, match="not package names"):
            await wb.add_dependency("rust", bad)
    with pytest.raises(ValueError, match="not package names"):
        await wb.add_dependency("rust", ["serde"], features=["--offline"])
    with pytest.raises(ValueError, match="for Rust"):
        await wb.add_dependency("go", ["golang.org/x/sync"], dev=True)
    with pytest.raises(ValueError, match="no Cargo.toml in app"):
        await wb.add_dependency("rust", ["serde"], project="app")
    with pytest.raises(ValueError, match="no go.mod"):
        await wb.add_dependency("go", ["golang.org/x/sync"])


async def test_add_dependency_runs_cargo_add_or_go_get_in_the_project(wb, monkeypatch):
    monkeypatch.setattr(wb, "_chat", lambda: "deps2")
    ws = wb.WORK / "chats" / "deps2"
    wb.write_file("crab/Cargo.toml", "[package]\nname = 'crab'\n")
    wb.write_file("gopher/go.mod", "module example.com/gopher\n")
    calls = []

    async def fake_run(argv, timeout, stdin=None, extra_env=None, cwd=None):
        calls.append((argv, cwd))
        return {"exit_code": 0}

    monkeypatch.setattr(wb, "_run", fake_run)
    await wb.add_dependency("Rust", ["serde@1.0", "tokio"], project="crab", features=["serde/derive"])
    await wb.add_dependency("rust", ["proptest"], project="crab", dev=True)
    await wb.add_dependency("go", ["github.com/spf13/cobra@v1.8.0"], project="gopher")
    assert calls == [
        (["cargo", "add", "--features", "serde/derive", "serde@1.0", "tokio"], ws / "crab"),
        (["cargo", "add", "--dev", "proptest"], ws / "crab"),
        (["go", "get", "github.com/spf13/cobra@v1.8.0"], ws / "gopher"),
    ]


def test_the_outline_finds_rust_and_go_definitions(wb):
    rust = ["use std::fmt;", "pub struct Point {", "    x: i32,", "}", "impl fmt::Display for Point {",
            "    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {", "pub(crate) async fn load() {}",
            "enum Shape { Circle }", "trait Area {}", "macro_rules! square {", "let x = 5;", "type Id = u64;"]
    found = wb._outline(rust)
    for n in (2, 5, 6, 7, 8, 9, 10):
        assert f"{n:>5}  " in found, (n, found)
    for n in (1, 3, 11):
        assert f"{n:>5}  " not in found, (n, found)
    go = ["package main", "import \"fmt\"", "type Server struct {", "type Handler interface {",
          "func main() {", "func (s *Server) Run() error {", "    fmt.Println(1)", "type ("]
    found = wb._outline(go)
    for n in (3, 4, 5, 6):
        assert f"{n:>5}  " in found, (n, found)
    for n in (1, 2, 7):
        assert f"{n:>5}  " not in found, (n, found)


@pytest.mark.skipif(shutil.which("go") is None, reason="Go isn't installed here (it is in the workbench image)")
async def test_go_builds_and_runs(wb, monkeypatch):
    monkeypatch.setattr(wb, "_chat", lambda: "gobuild")
    wb.write_file("hello/go.mod", "module example.com/hello\n\ngo 1.22\n")
    wb.write_file("hello/main.go", 'package main\n\nimport "fmt"\n\nfunc main() { fmt.Println("hi from go") }\n')
    r = await wb.run_shell("cd hello && go run .", timeout=300)
    assert r["exit_code"] == 0, r
    assert r["stdout"].strip() == "hi from go"
    assert (wb.WORK / ".cache" / "go-build").is_dir()


@pytest.mark.skipif(shutil.which("cargo") is None, reason="Rust isn't installed here (it is in the workbench image)")
async def test_rust_builds_and_runs(wb, monkeypatch):
    monkeypatch.setattr(wb, "_chat", lambda: "rustbuild")
    r = await wb.run_shell("cargo new --vcs none hello && cd hello && cargo run --quiet", timeout=600)
    assert r["exit_code"] == 0, r
    assert r["stdout"].strip() == "Hello, world!"
