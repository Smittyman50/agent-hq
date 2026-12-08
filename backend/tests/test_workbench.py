"""The workbench MCP server: run code, files, saved scripts, confinement, timeouts."""

from __future__ import annotations

import importlib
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
