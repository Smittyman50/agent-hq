"""Desktops' and workbenches' tool servers answer only Agent HQ: each container gets a bearer
token of its own (app/resources.py, sync_token), its servers check it (workbench_mcp.py,
desktop/tool_token.py, and desktop/playwright_proxy.py in front of Playwright MCP), and Agent HQ
sends it with every call. So code in one container can't call another's tools directly."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import String, select as sa_select, type_coerce

from app import db, resources
from app.models import Resource, ToolServer
from app.runtime import mcp_toolset
from app.webhooks import unseal

from .test_resources import docker  # noqa: F401  (the fake Docker's fixture)

ROOT = Path(__file__).resolve().parents[2]
ENV = "AGENT_HQ_TOOL_TOKEN="


def _env_token(docker, name: str) -> str | None:
    env = docker.containers[f"ahq-{name}"]["body"]["Env"]
    return next((e[len(ENV):] for e in env if e.startswith(ENV)), None)


def _sent(res: dict) -> set[str]:
    """What Agent HQ sends to the resource's tool servers."""
    with db.session() as s:
        return {unseal(s.get(ToolServer, x["id"]).headers["Authorization"]) for x in res["servers"]}


async def _create(hq, kind: str) -> dict:
    r = await hq.http.post("/api/resources", json={"kind": kind})
    assert r.status_code == 201, r.text
    return r.json()


async def test_each_desktop_and_workbench_gets_a_token_of_its_own(hq, docker):
    made = [await _create(hq, k) for k in ("desktop", "desktop", "workbench", "workbench")]
    tokens = [_env_token(docker, r["name"]) for r in made]
    assert all(t and len(t) >= 40 for t in tokens) and len(set(tokens)) == 4
    for res, token in zip(made, tokens):
        assert _sent(res) == {f"Bearer {token}"}  # a desktop's two servers share its one token
        assert res["token_current"] is True
        assert "mcp_token" not in res and token not in str(res)
    listed = (await hq.http.get("/api/resources")).text
    assert not any(t in listed for t in tokens)


async def test_recreating_keeps_the_token(hq, docker):
    res = await _create(hq, "workbench")
    token = _env_token(docker, res["name"])
    await hq.http.post(f"/api/resources/{res['id']}/recreate")
    assert _env_token(docker, res["name"]) == token and _sent(res) == {f"Bearer {token}"}


def _forget(res: dict, docker) -> None:
    """As it was before tokens: none stored, none sent, none in the container."""
    with db.session() as s:
        row = s.get(Resource, res["id"])
        row.mcp_token = None
        s.add(row)
        for t in resources.servers_of(s, row.id):
            t.headers = {"X-Mine": "kept"}
            s.add(t)
        s.commit()
    c = docker.containers[f"ahq-{res['name']}"]
    c["Config"]["Env"] = [e for e in c["Config"]["Env"] if not e.startswith(ENV)]


async def test_ones_made_before_tokens_get_one(hq, docker, monkeypatch):
    monkeypatch.setattr(resources.settings, "auto_recreate_kinds", "workbench")
    wb, desk = await _create(hq, "workbench"), await _create(hq, "desktop")
    for res in (wb, desk):
        _forget(res, docker)
    assert resources.sync_tokens() == 2 and resources.sync_tokens() == 0  # at startup
    # Agent HQ sends it at once (the old container ignores it); other headers stay.
    with db.session() as s:
        assert unseal(s.get(ToolServer, wb["servers"][0]["id"]).headers["X-Mine"]) == "kept"
    # Until the container is recreated, the page says so.
    listed = {r["name"]: r for r in (await hq.http.get("/api/resources")).json()["resources"]}
    assert listed["workbench-1"]["token_current"] is False and listed["desktop-1"]["token_current"] is False
    # An idle one is recreated by itself (desktops: test_auto_recreate.py), or by you.
    assert await resources.auto_recreate_pass(hq.broker.r) == {"workbench-1": "recreated"}
    assert await resources.auto_recreate_pass(hq.broker.r) == {}
    r = (await hq.http.post(f"/api/resources/{desk['id']}/recreate")).json()
    assert r["token_current"] is True
    for res in (wb, desk):
        assert _sent(res) == {f"Bearer {_env_token(docker, res['name'])}"}


async def test_a_compose_one_gets_its_token_when_taken_over(hq, docker):
    docker.add_compose("workbench-1", [{"Type": "volume", "Name": "agent-hq_workbench-1", "Source": "/x",
                                        "Destination": "/work", "RW": True}], networks=("agent-hq_workbench",))
    res = (await hq.http.post("/api/resources/adopt")).json()[0]
    with db.session() as s:
        assert s.get(Resource, res["id"]).mcp_token is None  # compose runs it: nothing to give it
    r = await hq.http.post(f"/api/resources/{res['id']}/take-over")
    assert r.status_code == 200, r.text
    assert _env_token(docker, "workbench-1") and _sent(res) == {f"Bearer {_env_token(docker, 'workbench-1')}"}


async def test_editing_the_tool_server_cant_lose_the_token(hq, docker):
    res = await _create(hq, "workbench")
    srv = res["servers"][0]
    r = await hq.http.put(f"/api/tool-servers/{srv['id']}", json={"name": srv["name"], "url": srv["url"], "headers": {}})
    assert r.status_code == 200, r.text
    assert _sent(res) == {f"Bearer {_env_token(docker, res['name'])}"}


async def test_the_token_is_encrypted_at_rest(hq, docker, monkeypatch):
    from app import webhooks
    from app.config import settings

    def stored() -> str:
        t = Resource.__table__
        with db.session() as s:
            return s.connection().execute(sa_select(type_coerce(t.c.mcp_token, String()))).scalar_one()

    monkeypatch.setattr(settings, "secret_key", "")
    res = await _create(hq, "workbench")
    token = _env_token(docker, res["name"])
    assert stored() == token  # no key yet: stored as it is, like every other secret
    monkeypatch.setattr(settings, "secret_key", "a long passphrase for tests")
    webhooks.seal_existing()  # the next start with a key
    assert stored().startswith(webhooks.SEALED) and token not in stored()
    with db.session() as s:
        assert s.get(Resource, res["id"]).mcp_token == token
    assert _sent(res) == {f"Bearer {token}"}


# --------------------------------------------------------------------------- the servers


TOKENS = {"workbench": "bench-0123456789", "desktop": "screen-0123456789", "browser": "screen-0123456789"}


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _up(url: str, proc: subprocess.Popen) -> None:
    end = time.time() + 60
    while time.time() < end and proc.poll() is None:
        try:
            httpx.get(url, timeout=1)
            return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise AssertionError(f"{url} didn't start")


@pytest.fixture(scope="module")
def servers(tmp_path_factory):
    """The real workbench and desktop servers, and the Playwright proxy in front of a second,
    unprotected workbench server standing in for Playwright MCP."""
    procs, urls = [], {}

    def run(name: str, script: str, port_env: str, **env) -> None:
        port = _port()
        base = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_HQ_")}
        procs.append(subprocess.Popen([sys.executable, str(ROOT / script)],
                                      env={**base, port_env: str(port), **env}))
        urls[name] = f"http://127.0.0.1:{port}"
        _up(urls[name] + "/mcp", procs[-1])

    try:
        run("workbench", "workbench/workbench_mcp.py", "WORKBENCH_PORT", AGENT_HQ_TOOL_TOKEN=TOKENS["workbench"],
            WORKBENCH_DIR=str(tmp_path_factory.mktemp("wb")))
        run("desktop", "desktop/desktop_mcp.py", "DESKTOP_MCP_PORT", AGENT_HQ_TOOL_TOKEN=TOKENS["desktop"])
        run("open", "workbench/workbench_mcp.py", "WORKBENCH_PORT", WORKBENCH_DIR=str(tmp_path_factory.mktemp("open")))
        run("browser", "desktop/playwright_proxy.py", "PLAYWRIGHT_PROXY_PORT", AGENT_HQ_TOOL_TOKEN=TOKENS["desktop"],
            PLAYWRIGHT_UPSTREAM=urls["open"])
        run("browser-down", "desktop/playwright_proxy.py", "PLAYWRIGHT_PROXY_PORT", AGENT_HQ_TOOL_TOKEN=TOKENS["desktop"],
            PLAYWRIGHT_UPSTREAM=f"http://127.0.0.1:{_port()}")
        yield urls
    finally:
        for p in procs:
            p.terminate()


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.mark.parametrize("name", list(TOKENS))
async def test_calls_without_the_right_token_are_refused(servers, name):
    token = TOKENS[name]
    async with httpx.AsyncClient(timeout=20) as c:
        for auth in ({}, {"Authorization": "Bearer another-containers-token"}, {"Authorization": token}):
            for method in ("GET", "POST", "DELETE"):
                r = await c.request(method, servers[name] + "/mcp", json=INIT, headers={**ACCEPT, **auth})
                assert r.status_code == 401, (method, auth)
        r = await c.post(servers[name] + "/mcp", json=INIT, headers={**ACCEPT, "Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and "serverInfo" in r.text


def _toolset(url: str, token: str):
    return mcp_toolset(ToolServer(name="t", url=url + "/mcp", headers={"Authorization": f"Bearer {token}"}))


@pytest.mark.parametrize("name", ["workbench", "browser"])
async def test_agent_hq_calls_tools_with_the_token(servers, name):
    token = TOKENS[name]
    async with _toolset(servers[name], token) as ts:
        assert "run_shell" in {t.name for t in await ts.client.list_tools()}
        r = await ts.client.call_tool("run_shell", {"command": "echo hello; env"})
    assert "hello" in str(r)
    assert "AGENT_HQ_TOOL_TOKEN" not in str(r)  # not in the agent's shell
    assert token not in str(r)


async def test_the_proxy_says_when_the_browser_isnt_ready(servers):
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(servers["browser-down"] + "/mcp", json=INIT,
                         headers={**ACCEPT, "Authorization": f"Bearer {TOKENS['browser']}"})
    assert r.status_code == 503 and "isn't ready" in r.text


def test_playwright_listens_inside_the_desktop_only():
    run = (ROOT / "desktop" / "services" / "playwright-mcp").read_text().split("exec s6-setuidgid")[1]
    assert "--host 127.0.0.1 --port 8932" in run and "0.0.0.0" not in run


def test_the_two_copies_of_the_check_are_the_same():
    def check(path: str) -> str:
        text = (ROOT / path).read_text(encoding="utf-8")
        return text[text.index('TOKEN_ENV = "'):text.index("    return []\n", text.index("def token_middleware"))]

    assert check("workbench/workbench_mcp.py") == check("desktop/tool_token.py")
    assert f'TOKEN_ENV = "{resources.TOKEN_ENV}"' in check("desktop/tool_token.py")


def test_a_recreated_desktops_browser_isnt_held_up_by_the_old_ones_lock(tmp_path):
    """The profile outlives the container, and so does Chromium's lock on it, which names the
    old container: Chromium wouldn't start until something cleared it."""
    chrome = tmp_path / "browsers" / "chromium-1" / "chrome"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("#!/bin/sh\necho started\n")
    chrome.chmod(0o755)
    profile = tmp_path / "agent-browser"
    profile.mkdir()
    lock = profile / "SingletonLock"
    for holder, kept in (("old-container-42", False), (f"{os.uname().nodename}-42", True)):
        lock.symlink_to(holder)
        run = subprocess.run(["bash", str(ROOT / "desktop" / "agent-browser")], capture_output=True, text=True,
                             env={**os.environ, "HOME": str(tmp_path), "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "browsers")})
        assert run.stdout == "started\n", run.stderr
        assert lock.is_symlink() is kept  # its own lock is Chromium's to look after
