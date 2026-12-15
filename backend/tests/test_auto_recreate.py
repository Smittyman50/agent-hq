"""Automatic recreate: once a deploy has rebuilt the workbench image, each idle workbench
moves to it by itself (files kept), and a run that starts meanwhile waits for it."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest

from app import db, resources
from app.models import Job, JobStatus, Resource, _now

from .test_resources import FakeDocker, docker  # noqa: F401  (the fake Docker and its fixture)

WB = "agent-hq/workbench:latest"


async def workbench(hq):
    a = await hq.agent(name="Mainframe", description="Codes")
    res = (await hq.http.post("/api/resources", json={"kind": "workbench", "agent_ids": [a["id"]]})).json()
    return a, res


async def run_pass(hq, docker):
    d = resources.Docker(url="http://docker", transport=__import__("httpx").MockTransport(docker.handler))
    return await resources.auto_recreate_pass(hq.broker.r, d)


def job(thread_id: str, agent_id: str, status: JobStatus) -> str:
    with db.session() as s:
        j = Job(origin_thread_id=thread_id, assignee_agent_id=agent_id, task="work", status=status)
        s.add(j)
        s.commit()
        return j.id


def set_status(job_id: str, status: JobStatus) -> None:
    with db.session() as s:
        j = s.get(Job, job_id)
        j.status = status
        s.add(j)
        s.commit()


async def test_an_idle_workbench_moves_to_the_rebuilt_image(hq, docker):
    a, res = await workbench(hq)
    before = docker.containers["ahq-workbench-1"]
    assert await run_pass(hq, docker) == {}  # nothing rebuilt yet: left alone
    docker.rebuild(WB)
    assert await run_pass(hq, docker) == {"workbench-1": "recreated"}
    after = docker.containers["ahq-workbench-1"]
    assert after is not before and after["Image"] == docker.ids[WB]
    assert after["State"]["Status"] == "running"
    # Same data: the volume is mounted again, not replaced.
    assert {m["Source"] for m in after["body"]["HostConfig"]["Mounts"]} == \
        {m["Source"] for m in before["Mounts"] if m["Type"] == "volume"} | \
        {m["Source"] for m in before["Mounts"] if m["Type"] == "bind"}
    assert "ahq-workbench-1" in docker.volumes
    assert await run_pass(hq, docker) == {}  # current now
    assert not await hq.broker.r.exists(resources.updating_key(res["id"]))


async def test_a_busy_workbench_waits_until_its_agents_are_done(hq, docker):
    a, res = await workbench(hq)
    t = await hq.thread(a["id"])
    j = job(t["id"], a["id"], JobStatus.running)  # e.g. waiting on your approval
    docker.rebuild(WB)
    old = docker.containers["ahq-workbench-1"]
    assert await run_pass(hq, docker) == {"workbench-1": "busy"}
    assert docker.containers["ahq-workbench-1"] is old
    set_status(j, JobStatus.queued)
    assert await run_pass(hq, docker) == {"workbench-1": "busy"}  # queued counts too
    set_status(j, JobStatus.done)
    assert await run_pass(hq, docker) == {"workbench-1": "recreated"}


async def test_a_sub_agent_on_the_workbench_counts_as_busy(hq, docker):
    a, res = await workbench(hq)
    with db.session() as s:
        servers = [t.id for t in resources.servers_of(s, res["id"])]
    from app.models import AgentDef

    with db.session() as s:  # a sub-agent its owner made, given the owner's workbench
        sub = AgentDef(name="Helper", model="fake:worker", is_subagent=True, tool_server_ids=servers)
        s.add(sub)
        s.commit()
        sub_id = sub.id
    t = await hq.thread(a["id"])
    job(t["id"], sub_id, JobStatus.running)
    docker.rebuild(WB)
    assert await run_pass(hq, docker) == {"workbench-1": "busy"}


async def test_work_that_starts_while_flagging_still_wins(hq, docker, monkeypatch):
    # Idle at the first look, busy at the second (after the flag): leave it, clear the flag.
    a, res = await workbench(hq)
    looks = iter([[], ["Mainframe"]])
    monkeypatch.setattr(resources, "busy_agents", lambda s, r: next(looks))
    docker.rebuild(WB)
    old = docker.containers["ahq-workbench-1"]
    assert await run_pass(hq, docker) == {"workbench-1": "busy"}
    assert docker.containers["ahq-workbench-1"] is old
    assert not await hq.broker.r.exists(resources.updating_key(res["id"]))


async def test_stopped_and_unmanaged_ones_are_left_alone(hq, docker):
    a, res = await workbench(hq)
    await hq.http.post(f"/api/resources/{res['id']}/stop")
    docker.rebuild(WB)
    assert await run_pass(hq, docker) == {}
    assert docker.containers["ahq-workbench-1"]["State"]["Status"] == "exited"  # still stopped
    with db.session() as s:  # docker compose runs it: not ours to recreate
        r = s.get(Resource, res["id"])
        r.managed = False
        s.add(r)
        s.commit()
    await hq.http.post(f"/api/resources/{res['id']}/start")
    assert await run_pass(hq, docker) == {}


# --------------------------------------------------------------------------- desktops


class Viewer:
    """A desktop as Agent HQ sees it over HTTP: its viewer's list of who is connected, and its
    tool servers, which answer 503 while the browser starts."""

    def __init__(self) -> None:
        self.reply = httpx.Response(200, json={"sessions": []})
        self.starting = 0
        self.asked: list[httpx.Request] = []

    def open(self, on: bool) -> None:
        self.reply = httpx.Response(200, json={"sessions": [{"id": "1", "role": "controller"}] if on else []})

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.asked.append(req)
        if req.url.port == 3000:
            return httpx.Response(self.reply.status_code, content=self.reply.content, headers=self.reply.headers)
        if req.url.port == resources.BROWSER_MCP_PORT and self.starting:
            self.starting -= 1
            return httpx.Response(503)
        return httpx.Response(400)


@pytest.fixture
async def desktop(hq, docker, monkeypatch):
    """An agent's idle desktop whose image was rebuilt, with no idle time to wait out."""
    viewer = Viewer()
    monkeypatch.setattr(resources, "_desktop_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(viewer.handler)))
    monkeypatch.setattr(resources.settings, "auto_recreate_desktop_idle", 0)
    a = await hq.agent(name="Snake Eyes", description="Browses")
    res = (await hq.http.post("/api/resources", json={"kind": "desktop", "agent_ids": [a["id"]]})).json()
    docker.rebuild("agent-hq/desktop:latest")
    return a, res, viewer


async def test_an_idle_desktop_is_recreated_by_itself(hq, docker, desktop):
    _, res, viewer = desktop
    viewer.starting = 1
    before = docker.containers["ahq-desktop-1"]
    assert await run_pass(hq, docker) == {"desktop-1": "recreated"}
    after = docker.containers["ahq-desktop-1"]
    assert after is not before and after["body"]["HostConfig"]["Mounts"][0]["Source"] == "ahq-desktop-1"
    # It asked the viewer, with its password, and waited for the browser before letting runs in.
    asked = viewer.asked[0]
    assert str(asked.url) == "http://desktop-1:3000/desktops/desktop-1/api/sessions"
    assert asked.headers["authorization"].startswith("Basic ")
    assert len([q for q in viewer.asked if q.url.port == resources.BROWSER_MCP_PORT]) == 2
    assert not await hq.broker.r.exists(resources.updating_key(res["id"]))
    assert await run_pass(hq, docker) == {}


async def test_a_desktop_you_are_using_is_left_alone(hq, docker, desktop):
    a, res, viewer = desktop
    old = docker.containers["ahq-desktop-1"]
    viewer.open(True)  # its viewer is open, whether or not you took control
    assert await run_pass(hq, docker) == {"desktop-1": "busy"}
    viewer.open(False)
    assert (await hq.http.post(f"/api/agents/{a['id']}/desktop/take", json={})).status_code == 200
    assert await run_pass(hq, docker) == {"desktop-1": "busy"}
    await hq.http.post(f"/api/agents/{a['id']}/desktop/release", json={})
    await hq.broker.set_request(res["servers"][0]["id"], {"agent": "Snake Eyes", "thread_id": "t"}, ttl=60)
    assert await run_pass(hq, docker) == {"desktop-1": "busy"}  # waiting for you to take over
    await hq.broker.release_control(res["servers"][0]["id"], "")
    assert docker.containers["ahq-desktop-1"] is old
    assert await run_pass(hq, docker) == {"desktop-1": "recreated"}


async def test_a_desktop_that_cant_say_is_left_alone(hq, docker, desktop):
    _, _, viewer = desktop
    for reply in (httpx.Response(404), httpx.Response(401), httpx.Response(200, text="<html>"),
                  httpx.Response(200, json=[]), httpx.Response(200, json={"sessions": None})):
        viewer.reply = reply
        assert await run_pass(hq, docker) == {"desktop-1": "busy"}, reply


async def test_a_desktop_opened_at_the_last_moment_is_left_alone(hq, docker, desktop, monkeypatch):
    _, res, _ = desktop
    looks = iter([False, True])  # closed at the first look, open after the flag

    async def viewer_open(r):
        return next(looks)

    monkeypatch.setattr(resources, "viewer_open", viewer_open)
    old = docker.containers["ahq-desktop-1"]
    assert await run_pass(hq, docker) == {"desktop-1": "busy"}
    assert docker.containers["ahq-desktop-1"] is old
    assert not await hq.broker.r.exists(resources.updating_key(res["id"]))


async def test_a_desktop_waits_until_it_has_been_idle_a_while(hq, docker, desktop, monkeypatch):
    a, res, viewer = desktop
    monkeypatch.setattr(resources.settings, "auto_recreate_desktop_idle", 600)
    clock = [1000.0]
    monkeypatch.setattr(resources.time, "monotonic", lambda: clock[0])

    async def after(seconds: float) -> str:
        clock[0] += seconds
        return (await run_pass(hq, docker))["desktop-1"]

    assert await after(0) == "busy"      # the first look starts the count
    assert await after(590) == "busy"
    viewer.open(True)                    # you look in: it starts again once you leave
    assert await after(5) == "busy"
    viewer.open(False)
    assert await after(590) == "busy"
    t = await hq.thread(a["id"])
    j = job(t["id"], a["id"], JobStatus.done)  # a quick job between two looks counts too
    with db.session() as s:
        row = s.get(Job, j)
        row.finished_at = _now()
        s.add(row)
        s.commit()
    assert await after(20) == "busy"
    with db.session() as s:
        row = s.get(Job, j)
        row.finished_at = _now() - timedelta(seconds=700)
        s.add(row)
        s.commit()
    assert await after(590) == "busy"
    assert await after(20) == "recreated"


async def test_a_run_waits_for_the_recreate_to_finish(hq):
    resources.use(hq.broker.r)
    await hq.broker.r.set(resources.updating_key("res1"), "1", ex=30)
    waiter = asyncio.create_task(resources.wait_while_updating("res1"))
    await asyncio.sleep(0.8)
    assert not waiter.done()  # held while the container is being replaced
    await hq.broker.r.delete(resources.updating_key("res1"))
    await asyncio.wait_for(waiter, 2)
    # Not being recreated, or not a resource at all: no wait.
    await asyncio.wait_for(resources.wait_while_updating("res2"), 0.5)
    await asyncio.wait_for(resources.wait_while_updating(None), 0.5)


async def test_a_turn_on_a_workbench_being_recreated_starts_once_it_is_back(hq):
    import sys
    from pathlib import Path

    from pydantic_ai import ModelResponse, TextPart

    from app.models import ToolServer

    from .conftest import SCRIPTS

    SCRIPTS["plain"] = lambda messages, info: ModelResponse(parts=[TextPart("done")])
    await hq.start_worker()
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": "demo", "transport": "stdio", "command": sys.executable,
        "args": [str(Path(__file__).parent / "demo_mcp_server.py")]})).json()
    with db.session() as s:
        row = s.get(ToolServer, srv["id"])
        row.resource_id = "res-being-recreated"
        s.add(row)
        s.commit()
    a = await hq.agent(name="Coder", model="fake:plain", tool_server_ids=[srv["id"]])
    t = await hq.thread(a["id"])
    await hq.broker.r.set(resources.updating_key("res-being-recreated"), "1", ex=30)
    await hq.say(t["id"], "go")
    await asyncio.sleep(2)
    assert not [m for m in hq.messages(t["id"]) if m.role == "agent"]  # held, not failed
    await hq.broker.r.delete(resources.updating_key("res-being-recreated"))
    assert await hq.wait_agent_replies(t["id"], 1, timeout=20) == ["done"]
