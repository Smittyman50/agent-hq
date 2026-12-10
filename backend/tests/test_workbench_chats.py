"""Each chat gets its own workbench folder, so a new chat starts from a clean slate.

Regression (2026-11-18): /work was one folder for every chat. Asked in a new chat to build
a game, H-Tech found the last chat's game there and spent 70 requests going over it.
"""

from __future__ import annotations

import base64
import importlib
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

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


@pytest.fixture(scope="module")
def wb_url(wb):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(wb.mcp.http_app(path="/mcp"), host="127.0.0.1",
                                           port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True


def _server(url, desktop=False):
    from app.models import ToolServer, Transport

    return ToolServer(name="workbench-1", transport=Transport.http, url=url, desktop=desktop)


async def _call(url, chat, tool, args):
    from app.runtime import mcp_toolset

    ts = mcp_toolset(_server(url), chat)
    async with ts:
        r = await ts.client.call_tool(tool, args, raise_on_error=False)
    text = " ".join(getattr(p, "text", "") for p in r.content).strip()
    try:
        return json.loads(text)
    except ValueError:
        return text


async def test_each_chat_sees_only_its_own_files(wb, wb_url):
    assert "wrote" in await _call(wb_url, "chat-a", "write_file", {"path": "game/main.py", "content": "print(1)"})
    assert "print(1)" in await _call(wb_url, "chat-a", "read_file", {"path": "game/main.py"})
    # a new chat starts empty: no game/ to find
    listing = await _call(wb_url, "chat-b", "list_files", {})
    assert not any("game" in str(x) for x in (listing if isinstance(listing, list) else [listing]))
    r = await _call(wb_url, "chat-b", "run_shell", {"command": "pwd; ls -A"})
    cwd, *files = r["stdout"].split()
    assert cwd.endswith("/chats/chat-b") and "game" not in files
    assert (wb.WORK / "chats" / "chat-a" / "game" / "main.py").exists()


async def test_the_chat_folder_is_the_whole_workspace(wb, wb_url):
    other = str(wb.WORK / "chats" / "chat-a" / "game" / "main.py")
    r = await _call(wb_url, "chat-b", "read_file", {"path": other})
    assert "outside your workspace" in str(r)
    r = await _call(wb_url, "chat-b", "read_file", {"path": "../chat-a/game/main.py"})
    assert "outside your workspace" in str(r)


async def test_venv_and_saved_scripts_carry_over_between_chats(wb, wb_url):
    r = await _call(wb_url, "chat-a", "run_python", {"code": "import sys; print(sys.prefix)"})
    assert r["stdout"].strip() == str(wb.VENV)
    await _call(wb_url, "chat-a", "save_script", {"name": "say_hi", "description": "hi", "code": "print('hi')"})
    assert "say_hi" in await _call(wb_url, "chat-b", "list_scripts", {})
    assert (await _call(wb_url, "chat-b", "run_script", {"name": "say_hi"}))["stdout"].strip() == "hi"


async def test_attachments_go_in_and_out_of_the_chats_folder(wb, wb_url):
    from app import attachments as att

    class A:
        name, data = "notes.txt", b"hello"

    srv = _server(wb_url)
    r = await att.to_workbench(srv, A(), "inbox/notes.txt", chat="chat-c")
    assert r["path"] == "inbox/notes.txt"
    assert (wb.WORK / "chats" / "chat-c" / "inbox" / "notes.txt").read_bytes() == b"hello"
    assert await att.fetch_file(srv, "inbox/notes.txt", chat="chat-c") == ("notes.txt", b"hello")
    with pytest.raises(Exception):
        await att.fetch_file(srv, "inbox/notes.txt", chat="chat-d")


async def test_no_chat_means_the_whole_workbench(wb, wb_url):
    # an older Agent HQ, or a client of your own, names no chat
    r = await _call(wb_url, None, "run_shell", {"command": "pwd"})
    assert r["stdout"].strip() == str(wb.WORK)
    r = await _call(wb_url, "../../etc", "run_shell", {"command": "pwd"})  # a bad id is ignored
    assert r["stdout"].strip() == str(wb.WORK)


def test_header_goes_to_workbenches_not_desktops():
    from app.runtime import CHAT_HEADER, mcp_toolset

    assert mcp_toolset(_server("http://wb/mcp"), "t1")._static_headers == {CHAT_HEADER: "t1"}
    assert not mcp_toolset(_server("http://desk/mcp", desktop=True), "t1")._static_headers
    assert not mcp_toolset(_server("http://wb/mcp"))._static_headers


async def test_a_run_survives_more_tool_errors_than_the_retry_limit(wb, wb_url):
    # Regression (2026-11-18): the fallback model missed with edit_file four times in a row
    # on a big file; each miss used one of the tool's 3 retries and the fourth ended the run
    # with no reply at all. Errors now come back as failed tool results instead.
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from app.runtime import mcp_toolset

    await _call(wb_url, "chat-e", "write_file", {"path": "engine.py", "content": "x = 1\n"})
    errors = []

    def model(messages, info: AgentInfo):
        last = messages[-1].parts[-1]
        if isinstance(last, ToolReturnPart) or getattr(last, "tool_name", None):
            errors.append(str(getattr(last, "content", "")))
        if len(errors) < 6:
            return ModelResponse(parts=[ToolCallPart("edit_file", {"path": "engine.py", "old_text": f"y = {len(errors)}",
                                                                   "new_text": "z"}, tool_call_id=f"e{len(errors)}")])
        return ModelResponse(parts=[TextPart("I couldn't find that code; engine.py has x = 1.")])

    agent = Agent(FunctionModel(model), toolsets=[mcp_toolset(_server(wb_url), "chat-e")])
    result = await agent.run("fix engine.py")
    assert result.output.startswith("I couldn't find")
    assert len(errors) == 6 and all("isn't in engine.py" in e for e in errors)



async def test_the_workbench_s_instructions_reach_the_model(wb, wb_url):
    # 2026-12-08: pydantic-ai leaves a server's instructions out by default, so none of the
    # workbench's guidance reached the model. Agent HQ's own servers now send theirs.
    from pydantic_ai import RunContext
    from pydantic_ai.models.test import TestModel
    from pydantic_ai.usage import RunUsage

    from app.models import ToolServer
    from app.runtime import mcp_toolset

    own = mcp_toolset(ToolServer(name="workbench-1", url=wb_url, resource_id="r1"), "chat-a")
    other = mcp_toolset(ToolServer(name="catalog-thing", url=wb_url), "chat-a")
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    async with own, other:
        mine = await own.get_instructions(ctx)
        assert mine is not None and "relative paths" in mine.content and "costs a model request" in mine.content
        assert await other.get_instructions(ctx) is None



async def test_a_workbench_file_can_be_read_for_read_document(wb, wb_url):
    # 2026-12-10: read_document was called with workbench paths six times in one step;
    # it now reads the file from the workbench when no knowledge document matches.
    from app.attachments import read_workbench_text
    from app.models import ToolServer

    await _call(wb_url, "chat-a", "write_file", {"path": "dk/barrels.py", "content": "ROLL = 1\n"})
    srv = ToolServer(name="workbench-1", url=wb_url, resource_id="r1")
    assert await read_workbench_text(srv, "dk/barrels.py", chat="chat-a") == "ROLL = 1"
    with pytest.raises(RuntimeError):
        await read_workbench_text(srv, "dk/missing.py", chat="chat-a")
