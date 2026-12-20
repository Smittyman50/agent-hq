"""Tool approvals, end to end, with an agent calling a real workbench over MCP."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from sqlmodel import select

from app import db
from app.config import settings
from app.models import ToolApproval

WB_DIR = Path(__file__).resolve().parents[2] / "workbench"


@pytest.fixture(scope="module")
def workdir(tmp_path_factory):
    return tmp_path_factory.mktemp("bench")


async def _setup(hq, workdir, model="fake:coder", rules=None):
    launch = ("import sys; sys.path.insert(0, %r); import workbench_mcp as w; "
              "w.WORK.mkdir(parents=True, exist_ok=True); w.ensure_venv(); w.mcp.run()") % str(WB_DIR)
    body = {"name": "bench", "transport": "stdio", "command": sys.executable, "args": ["-c", launch],
            "env": {"WORKBENCH_DIR": str(workdir)}}
    if rules is not None:
        body["approval_rules"] = rules
    srv = (await hq.http.post("/api/tool-servers", json=body)).json()
    a = await hq.agent(name="Flint", model=model, tool_server_ids=[srv["id"]])
    return srv, a, await hq.thread(a["id"])


async def _pending(hq, n=1, timeout=20):
    for _ in range(timeout * 20):
        rows = (await hq.http.get("/api/tool-approvals?status=pending")).json()
        if len(rows) >= n:
            return rows
        await asyncio.sleep(0.05)
    raise AssertionError("no approval request appeared")


async def test_probe_shows_the_servers_suggested_approvals(hq, workdir):
    srv, _, _ = await _setup(hq, workdir)
    tools = {t["name"]: t for t in (await hq.http.get(f"/api/tool-servers/{srv['id']}/tools")).json()}
    assert tools["run_python"]["suggested_approval"] == "ask" and tools["run_python"]["approval"] == "ask"
    assert tools["read_file"]["approval"] == "allow"
    await hq.http.put(f"/api/tool-servers/{srv['id']}", json={**srv, "approval_rules": {"run_python": "allow"}})
    tools = {t["name"]: t for t in (await hq.http.get(f"/api/tool-servers/{srv['id']}/tools")).json()}
    assert tools["run_python"]["approval"] == "allow" and tools["run_python"]["suggested_approval"] == "ask"
    bad = await hq.http.put(f"/api/tool-servers/{srv['id']}", json={**srv, "approval_rules": {"x": "maybe"}})
    assert bad.status_code == 422


def test_ask_changes_lets_only_read_only_tools_run_unasked():
    from app import audit
    from app.approvals import META_KEY, mode_for

    rules = {"*": "ask_changes"}
    assert mode_for(rules, "delete_vm") == "ask"
    assert mode_for(rules, "list_vms", read_only=True) == "allow"
    # What the server suggests and your own rule for the tool both come first.
    assert mode_for(rules, "write_file", {META_KEY: "allow"}) == "allow"
    assert mode_for(rules, "list_vms", {META_KEY: "ask"}, read_only=True) == "ask"
    assert mode_for({**rules, "delete_vm": "block"}, "delete_vm") == "block"
    assert mode_for({}, "delete_vm") == "allow"  # a server without the rule is as before
    assert audit.mode_source(rules, "delete_vm", None) == "server"
    assert audit.mode_source({}, "delete_vm", None) == "default"


PLAIN = """
from fastmcp import FastMCP
m = FastMCP("plain")
@m.tool(annotations={"readOnlyHint": True})
def look() -> str: return "seen"
@m.tool
def run_python(code: str) -> str: return "ran it"
m.run()
"""


async def test_a_new_server_asks_before_tools_not_marked_read_only(hq):
    await hq.start_worker()
    body = {"name": "plain", "transport": "stdio", "command": sys.executable, "args": ["-c", PLAIN]}
    srv = (await hq.http.post("/api/tool-servers", json=body)).json()
    assert srv["approval_rules"] == {"*": "ask_changes"}
    tools = {t["name"]: t["approval"] for t in (await hq.http.get(f"/api/tool-servers/{srv['id']}/tools")).json()}
    assert tools == {"look": "allow", "run_python": "ask"}

    a = await hq.agent(name="Flint", model="fake:coder", tool_server_ids=[srv["id"]])
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "go")
    [req] = await _pending(hq)
    assert req["tool"] == "run_python"
    await hq.http.post(f"/api/tool-approvals/{req['id']}/decide", json={"approve": True})
    assert "ran it" in (await hq.wait_agent_replies(t["id"], 1))[0]

    # Ticking Only reads on the server covers every tool.
    await hq.http.put(f"/api/tool-servers/{srv['id']}", json={**srv, "read_only": True})
    tools = {t["name"]: t["approval"] for t in (await hq.http.get(f"/api/tool-servers/{srv['id']}/tools")).json()}
    assert tools == {"look": "allow", "run_python": "allow"}


async def test_who_starts_on_ask_changes(hq):
    async def add(**body):
        return await hq.http.post("/api/tool-servers", json={"url": "http://x:1/mcp", **body})

    assert (await add(name="screen", desktop=True)).json()["approval_rules"] == {}
    assert (await add(name="open", approval_rules={})).json()["approval_rules"] == {}
    assert (await add(name="bad", approval_rules={"a_tool": "ask_changes"})).status_code == 422
    # An import keeps what the export says, and a server it says nothing about starts careful.
    await hq.http.post("/api/agents/import", json={"tool_servers": [
        {"name": "kept", "url": "http://x:2/mcp", "approval_rules": {}},
        {"name": "fresh", "url": "http://x:3/mcp"}, {"name": "open", "description": "again"}]})
    rules = {t["name"]: t["approval_rules"] for t in (await hq.http.get("/api/tool-servers")).json()}
    assert rules["kept"] == {} and rules["fresh"] == {"*": "ask_changes"} and rules["open"] == {}


async def test_call_waits_for_approval_then_runs(hq, workdir, monkeypatch):
    from app import subagents
    sent = []

    async def fake_notify(e):
        sent.append(e)
        return True

    monkeypatch.setattr(subagents, "notify", fake_notify)
    await hq.start_worker()
    _, _, t = await _setup(hq, workdir)
    await hq.say(t["id"], "what is 6*7?")
    [req] = await _pending(hq)
    assert req["tool"] == "run_python" and req["args"] == {"code": "print(6*7)"} and req["agent_name"] == "Flint"
    assert (await hq.http.get("/api/inbox/count")).json()["approvals"] == 1
    card = [m for m in hq.messages(t["id"]) if m.meta.get("kind") == "tool_approval"]
    assert card and card[0].meta["status"] == "pending"
    assert sent[0]["type"] == "tool_approval" and sent[0]["tool"] == "run_python"
    r = await hq.http.post(f"/api/tool-approvals/{req['id']}/decide", json={"approve": True})
    assert r.json()["status"] == "approved"
    assert await hq.wait_agent_replies(t["id"], 1) == ["42"]
    card = [m for m in hq.messages(t["id"]) if m.meta.get("kind") == "tool_approval"][0]
    assert card.meta["status"] == "approved"
    again = await hq.http.post(f"/api/tool-approvals/{req['id']}/decide", json={"approve": False})
    assert again.status_code == 409


async def test_denied_call_is_not_run(hq, workdir):
    await hq.start_worker()
    _, _, t = await _setup(hq, workdir)
    await hq.say(t["id"], "what is 6*7?")
    [req] = await _pending(hq)
    await hq.http.post(f"/api/tool-approvals/{req['id']}/decide", json={"approve": False, "note": "not now"})
    [reply] = await hq.wait_agent_replies(t["id"], 1)
    assert "denied" in reply and "not now" in reply and "42" not in reply


async def test_remembered_approval_skips_the_next_ask(hq, workdir):
    await hq.start_worker()
    _, _, t = await _setup(hq, workdir, model="fake:coder-2")
    await hq.say(t["id"], "twice")
    [req] = await _pending(hq)
    await hq.http.post(f"/api/tool-approvals/{req['id']}/decide", json={"approve": True, "remember_minutes": 60})
    assert await hq.wait_agent_replies(t["id"], 1) == ["42 | 42"]
    with db.session() as s:
        assert len(s.exec(select(ToolApproval)).all()) == 1  # asked once, not twice


async def test_your_rules_override_the_server(hq, workdir):
    await hq.start_worker()
    _, _, t = await _setup(hq, workdir, rules={"run_python": "allow"})
    await hq.say(t["id"], "go")
    assert await hq.wait_agent_replies(t["id"], 1) == ["42"]
    _, _, t2 = await _setup_named(hq, workdir, "bench2", {"*": "block"})
    await hq.say(t2["id"], "go")
    [reply] = await hq.wait_agent_replies(t2["id"], 1)
    assert reply.startswith("Not allowed: the user has blocked run_python")


async def _setup_named(hq, workdir, name, rules):
    launch = ("import sys; sys.path.insert(0, %r); import workbench_mcp as w; "
              "w.ensure_venv(); w.mcp.run()") % str(WB_DIR)
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": name, "transport": "stdio", "command": sys.executable, "args": ["-c", launch],
        "env": {"WORKBENCH_DIR": str(workdir)}, "approval_rules": rules})).json()
    a = await hq.agent(name=f"Agent-{name}", model="fake:coder", tool_server_ids=[srv["id"]])
    return srv, a, await hq.thread(a["id"])


async def test_no_decision_in_time(hq, workdir, monkeypatch):
    monkeypatch.setattr(settings, "approval_timeout_minutes", 0.02)  # ~1 second
    await hq.start_worker()
    _, _, t = await _setup(hq, workdir)
    await hq.say(t["id"], "go")
    [reply] = await hq.wait_agent_replies(t["id"], 1)
    assert "didn't approve run_python" in reply
    [row] = (await hq.http.get("/api/tool-approvals")).json()
    assert row["status"] == "expired"
    late = await hq.http.post(f"/api/tool-approvals/{row['id']}/decide", json={"approve": True})
    assert late.status_code == 409
